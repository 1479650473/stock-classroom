# backend/company —— 量化虚拟公司的业务事实层（Q3 + Q4 + P0-1 + P1 + P3 + P6-1）

> 纸面账户 + 风控引擎 + 证据库 + 审计 + 对外事件 inbox（Q3）；
> live 订单意向人审状态机 + 投委会评估 + 影子实盘（Q4）；
> 经营调度器 + 交易日历（P0-1：cadence 终于有消费者）；
> 告警接入（复用 `backend.notify`）+ 发件 outbox 重试（P1：写失败不再丢事件）；
> 模型监控事件生产者 + outbox 终态重放（P3：`model-monitor` Source 终于有数据源）；
> 工作台指标同步（P3-b：`workbench.db` 的 `run/run_metric` → `model_metrics.jsonl`）；
> 人工决策闭环（P6-1：驾驶舱回答 `attention` 回复 → `human-chat` Source 让工单继续）。
> 纯标准库（`sqlite3` / `decimal` / `json` / `hashlib` / `urllib`），零第三方依赖。

---

## 1. 定位与安全红线

本包是**可审计的业务事实层**，供 DSH 的 Source（`risk-monitor` / `account-paper` /
`model-monitor`）读取，也供 MCP 工具（`sc_paper_order_intent` 等）调用。

**红线（代码与测试同时保证）**

1. **本模块没有下单能力**。只有 `order intent` + 纸面成交；没有券商客户端、
   没有 `live` 桥接、没有真实账户、没有交易类网络请求。
   Q4 的 `live_intent` 也只是**意向 + 人审记录**：`record_execution` 仅登记
   “人已在券商侧执行”，**不下单、不询价、不写券商**。
2. **不读凭据、不访问外网**。模块内没有 `socket` / `requests` / 密钥读取；
   唯一的外呼是 P0-1 调度器用 `urllib` **只读 GET 本机运行时**的
   `/orchestrator/api/settings`（`127.0.0.1:<SC_AGENT_RUNTIME_PORT or 3082>`，
   header `x-orchestrator-request: 1`，超时 1.5s，失败静默回退默认表）。
   该请求不带凭据、不改运行时设置，测试全部用注入的 `fetcher` mock。
   **P1 告警**走 `backend.notify`：默认只写本机 `data/notifications.json`；
   只有当 `settings.json` 里显式配置了 `notify.webhook` 且 `notify.enabled` 时，
   notify 才会外发（那是通知中心既有行为，本包不新增任何外呼）。
3. **不写行情库**。公司库默认 `data/company.db`（可用构造参数或
   `SC_COMPANY_DB` 覆盖）；inbox 默认同目录 `company_inbox/`
   （`SC_COMPANY_INBOX` 覆盖）。影子实盘与调度器 EOD **只读**打开
   `data/kline.db`（URI `mode=ro`，`PRAGMA query_only=ON`，不建 sidecar；路径可用
   `SC_KLINE_DB` 覆盖）；交易日历优先**只读** `data/trade_calendar.json`
   （`SC_TRADE_CALENDAR` 可覆盖），只有日历不可用时才回退 kline.db。
   本包**绝不写入** `kline.db` / `minute.db` / `fundamental.db` 等行情库，也不写日历文件。
   **P3-b** 的指标同步只以 `mode=ro` 读 `data/workbench.db`（`SC_WORKBENCH_DB` 可覆盖），
   同样不写它；产出只有 `model_metrics.jsonl` 与同步状态文件。
4. **金额不允许 float 入账**：DB 列一律 `INTEGER` 分，API 用 `Decimal` 元；
   比例用定点字符串。测试覆盖 `0.1 + 0.2` 类问题。
5. **所有业务写操作必须写审计**；审计只 insert，DB 触发器禁止 UPDATE/DELETE。
6. **实盘永不 auto**（计划 §3.6 L5）：`live_intent` 只有人类能批准（`actor_kind`
   必填，`system` 一律 `human_required`），且必须 `confirmed=True`；
   数据库触发器保证“没有人类批准记录的行”**不可能**变成 `recorded_executed`
   （`unauthorized_executions()` 读数为 0）。

> 研究簿（`state='research'`）只能研究：`submit_intent` 会以
> `book_not_paper` 拒绝；`shadow` 与 `paper` 才允许纸面记账。
> Q4 新增 `state='live'`：只能产生 live 意向（人审），**不能**直接纸面记账。

---

## 2. 文件与职责

| 文件 | 职责 |
|---|---|
| `db.py` | `CompanyDB`：连接/WAL/schema、事务（`BEGIN IMMEDIATE`）、计数器、book registry |
| `money.py` | 元 ↔ 分、Decimal 量化（`ROUND_HALF_UP`）、比例字符串 |
| `util.py` | 时间（本地时区 ISO）/日期（`YYYY-MM-DD`）、确定性 JSON、sha256 |
| `models.py` | 只读 dataclass：`Account/Position/BookState/OrderIntent/Fill/RiskEvent/EvidenceEntry/AuditEntry/EODReport/InboxEvent` |
| `audit.py` | `AuditLog`：append-only + 哈希链 + payload 摘要 |
| `inbox.py` | `CompanyInbox`：扁平 JSONL（与 DSH Source 的 zod schema 对齐）、全局 `seq`、原子追加、事件便捷方法 |
| `paper.py` | `PaperAccount`：开户/意向/成交/快照/日终（费用与滑点复用工作台协议） |
| `risk.py` | `RiskEngine`：四类限额、四级读数、1 小时去重、事件落库 |
| `evidence.py` | `EvidenceStore`：证据登记、版本化撤回、过滤查询 |
| `live.py` | **Q4** `LiveIntentBook`：live 意向人审状态机（只记录、不下单） |
| `committee.py` | **Q4** `Committee`：投委会决策/投票/finalize/分歧留痕 |
| `shadow.py` | **Q4** `RealPrices` + `ShadowRunner`：真实收盘价 + 纸面成交的影子实盘 |
| `calendar.py` | **P0-1** `TradingCalendar`：交易所日历优先（只读 `data/trade_calendar.json`，懒加载 + 内存缓存）+ 行情库兜底（复用 `RealPrices`）；`source`/`calendar_loaded` 诊断 |
| `scheduler.py` | **P0-1** `CadenceProvider` + `Scheduler`：cadence → 门控 → 阶段任务（幂等 + 审计 + 线程入口 + CLI）；**P1** 每轮先 flush outbox、失败/部分失败/过期发告警 |
| `alerts.py` | **P1** 告警出口：`emit/list_alerts/unread_count`，复用 `backend.notify`（`kind="company"`），best-effort 永不抛 |
| `outbox.py` | **P1** 发件 outbox：写失败事件落库、退避重试、按原 `seq/id` 补发（`enqueue/flush/pending_count/failed_count`）；**P3** 终态重放（`list_failed/replay_failed`） |
| `model_monitor.py` | **P3** 模型监控事件生产者：消费指标 JSONL（`model_metrics.jsonl`）→ `model-monitor` inbox 事件，游标 + 状态机去重 + 告警（**只消费，不计算指标**） |
| `model_metrics_source.py` | **P3-b** 模型指标生产者：**只读**工作台库（`run`/`run_metric`）→ 映射 4 类指标 → 追加 `model_metrics.jsonl`；状态文件幂等去重（**只搬运，不计算指标**） |
| `human_replies.py` | **P6-1** 人工决策闭环：把驾驶舱对 `attention` 回复的回答写进 `human-chat.jsonl`（尾窗找原回复 / `not_attention` 闸门 / 幂等 409 / UTC 行 / 审计）；**只写文件，不下单、不碰工单状态** |
| `errors.py` | 稳定错误码（`book_not_paper` / `evidence_incomplete` / `human_required` / …） |
| `tests/test_company.py` | Q3 的 52 个 unittest（含真实双进程 inbox 并发） |
| `tests/test_q4.py` | Q4 的 37 个 unittest（含触发器越权、迁移、只读行情） |
| `tests/test_scheduler.py` | **P0-1** 的 43 个 unittest（日历 / cadence / 幂等 / 门控 / EOD / 迁移 / CLI） |
| `tests/test_calendar.py` | 交易日历升级的 34 个 unittest（真实日历抽查 / fixture 语义 / 回退与范围警告 / 旧签名兼容） |
| `tests/test_p1.py` | **P1** 的 44 个 unittest（告警存储/节流/过滤、outbox 状态机与退避、inbox↔outbox 集成、调度器 flush/告警、v3→v5 迁移、`--flush-outbox` CLI） |
| `tests/test_p3.py` | **P3** 的 43 个 unittest（指标 feed 容错/游标/状态机/告警、v4→v5 迁移、close 链 `model_check`、outbox 重放、`--outbox-list/--outbox-replay/--check-models` CLI） |
| `tests/test_model_sync.py` | **P3-b** 的 36 个 unittest（工作台→feed 映射/方向、策略前缀、幂等状态文件、run 过滤、feed 追加、审计、close 链 `model_sync`、`--sync-model-metrics` CLI、与 `model_monitor.check` 端到端） |
| `tests/test_p6.py` | **P6-1** 的 28 个 unittest（行格式/UTC/全局 seq/只追加/目录锁、unknown_reply、not_attention、文本边界、尾窗、幂等与并发 409、写失败→`InboxWriteError`+重试、审计摘要与哈希链、列表倒序/坏行/缺文件） |

---

## 3. 数据模型与表结构（SQLite）

连接：WAL、`synchronous=NORMAL`、`busy_timeout=30000`、`foreign_keys=ON`、
`isolation_level=None` + 显式 `BEGIN IMMEDIATE`。
schema 版本存 `meta.schema_version = 'company-db-v5'`（P3）。Q3 的
`company-db-v1`、Q4 的 `company-db-v2`、P0-1 的 `company-db-v3`、P1 的
`company-db-v4` 库在打开时都会被**自动迁移**（幂等 DDL + 版本号 bump +
`schema_migrated` 审计）；无法识别的版本仍然直接拒绝打开（`schema_version_mismatch`）。
迁移只增表/索引，不 drop、不改列，旧数据原样保留；重复打开不会重复迁移
（`schema_migrated` 只有一条）。

### 3.1 book（注册表）

```sql
CREATE TABLE book (
  book TEXT PRIMARY KEY, name TEXT NOT NULL DEFAULT '',
  state TEXT NOT NULL,                  -- paper / shadow / live / research / retired
  capital_fen INTEGER NOT NULL DEFAULT 0,
  strategy_ids TEXT NOT NULL DEFAULT '[]',
  limits_json TEXT NOT NULL DEFAULT '{}',
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL
);
```

### 3.2 account（纸面账户）

```sql
CREATE TABLE account (
  book TEXT PRIMARY KEY REFERENCES book(book),
  cash_fen INTEGER NOT NULL,
  initial_capital_fen INTEGER NOT NULL,
  high_water_mark_fen INTEGER NOT NULL,   -- 风控历史峰值（回撤基准）
  realized_pnl_fen INTEGER NOT NULL DEFAULT 0,
  opened_at TEXT NOT NULL, updated_at TEXT NOT NULL,
  last_eod_date TEXT, last_eod_nav_fen INTEGER
);
```

### 3.3 position / order_intent / fill

```sql
CREATE TABLE position (
  book TEXT NOT NULL, code TEXT NOT NULL, qty INTEGER NOT NULL,
  cost_fen INTEGER NOT NULL,             -- 含买入费用与滑点的现金成本
  last_price_fen INTEGER NOT NULL, updated_at TEXT NOT NULL,
  PRIMARY KEY (book, code)
);

CREATE TABLE order_intent (
  intent_id TEXT PRIMARY KEY, book TEXT NOT NULL, code TEXT NOT NULL,
  side TEXT NOT NULL, qty INTEGER NOT NULL, price_fen INTEGER NOT NULL,
  idempotency_key TEXT NOT NULL, actor TEXT NOT NULL, note TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL,                  -- pending / filled
  created_at TEXT NOT NULL, filled_at TEXT, fill_id TEXT,
  UNIQUE (book, idempotency_key)         -- 幂等键在 book 内唯一
);

CREATE TABLE fill (
  fill_id TEXT PRIMARY KEY,
  intent_id TEXT NOT NULL UNIQUE,        -- 一个 intent 最多一笔成交
  book TEXT NOT NULL, code TEXT NOT NULL, side TEXT NOT NULL,
  qty INTEGER NOT NULL, price_fen INTEGER NOT NULL,
  notional_fen INTEGER NOT NULL,
  commission_fen INTEGER NOT NULL, transfer_fen INTEGER NOT NULL,
  stamp_fen INTEGER NOT NULL, slippage_fen INTEGER NOT NULL,
  cash_delta_fen INTEGER NOT NULL, realized_pnl_fen INTEGER NOT NULL DEFAULT 0,
  at TEXT NOT NULL, trade_date TEXT NOT NULL, actor TEXT NOT NULL,
  created_at TEXT NOT NULL
);
CREATE INDEX idx_fill_book_date ON fill(book, trade_date);
```

### 3.4 account_day（日终净值序列）

```sql
CREATE TABLE account_day (
  book TEXT NOT NULL, trade_date TEXT NOT NULL,
  nav_fen INTEGER NOT NULL, cash_fen INTEGER NOT NULL,
  market_value_fen INTEGER NOT NULL, prev_nav_fen INTEGER,
  pnl_fen INTEGER NOT NULL, ret TEXT NOT NULL,   -- 定点小数，如 0.00989900
  positions_count INTEGER NOT NULL, computed_at TEXT NOT NULL,
  event_seq INTEGER,                            -- 对应的 inbox seq
  PRIMARY KEY (book, trade_date)
);
```

### 3.5 risk_state / risk_event

```sql
CREATE TABLE risk_state (               -- 去重窗口：同 (book,kind,level) 1 小时
  book TEXT NOT NULL, kind TEXT NOT NULL, level TEXT NOT NULL,
  last_at TEXT NOT NULL, value TEXT NOT NULL,
  PRIMARY KEY (book, kind, level)
);
CREATE TABLE risk_event (               -- 已上报的风控事件历史
  event_id INTEGER PRIMARY KEY AUTOINCREMENT,
  book TEXT NOT NULL, kind TEXT NOT NULL, level TEXT NOT NULL,
  value TEXT NOT NULL, limit_value TEXT NOT NULL, ratio TEXT NOT NULL,
  message TEXT NOT NULL, at TEXT NOT NULL, dedup_key TEXT NOT NULL,
  inbox_seq INTEGER
);
```

### 3.6 evidence（按 hypothesis 版本化）

```sql
CREATE TABLE evidence (
  evidence_id TEXT PRIMARY KEY, hypothesis TEXT NOT NULL, version INTEGER NOT NULL,
  strategy TEXT NOT NULL DEFAULT '', run_id TEXT NOT NULL,
  state TEXT NOT NULL,                  -- accepted / rejected / pending / retracted
  summary TEXT NOT NULL DEFAULT '', protocol_version TEXT NOT NULL,
  metric_definition_version TEXT NOT NULL DEFAULT '',
  manifest_hash TEXT NOT NULL, limitations TEXT NOT NULL DEFAULT '',
  actor TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
  retracted_at TEXT, retract_reason TEXT, retracted_by TEXT,
  UNIQUE (hypothesis, version)
);
```

### 3.7 audit / counters

```sql
CREATE TABLE audit (
  audit_id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts TEXT NOT NULL, actor TEXT NOT NULL,
  action TEXT NOT NULL, object_type TEXT NOT NULL, object_id TEXT NOT NULL,
  payload_sha256 TEXT NOT NULL, payload_bytes INTEGER NOT NULL,
  prev_hash TEXT NOT NULL, entry_hash TEXT NOT NULL
);

CREATE TRIGGER audit_no_update BEFORE UPDATE ON audit
BEGIN SELECT RAISE(ABORT, 'audit is append-only'); END;
CREATE TRIGGER audit_no_delete BEFORE DELETE ON audit
BEGIN SELECT RAISE(ABORT, 'audit is append-only'); END;

CREATE TABLE counters (name TEXT PRIMARY KEY, value INTEGER NOT NULL);
-- inbox seq: UPDATE counters SET value=value+1 WHERE name='inbox_seq' RETURNING value
```

### 3.8 live_intent（Q4：实盘意向人审状态机）

```sql
CREATE TABLE live_intent (
  intent_id           TEXT PRIMARY KEY,
  book                TEXT NOT NULL,
  code                TEXT NOT NULL,
  side                TEXT NOT NULL CHECK (side IN ('buy','sell')),
  qty                 INTEGER NOT NULL CHECK (qty > 0 AND qty % 100 = 0),
  price_fen           INTEGER NOT NULL CHECK (price_fen > 0),   -- 整数分，不是 REAL
  reason              TEXT NOT NULL,
  evidence_refs_json  TEXT NOT NULL DEFAULT '[]',               -- ["committee:cd-..."]
  status              TEXT NOT NULL CHECK (status IN
                        ('pending','approved','rejected','expired','recorded_executed')),
  requested_by        TEXT NOT NULL, requested_at TEXT NOT NULL,
  decided_by          TEXT,          -- 只有人类会出现在这里
  decided_by_kind     TEXT CHECK (decided_by_kind IS NULL
                                  OR decided_by_kind IN ('human','system')),
  decided_at          TEXT, decision_note TEXT NOT NULL DEFAULT '',
  approved_order_ref  TEXT,          -- 券商侧订单号（人执行后登记）
  idempotency_key     TEXT NOT NULL,
  UNIQUE (book, idempotency_key)
);

-- 安全不变量（DB 层，绕过 API 也拦得住）：
CREATE TRIGGER live_intent_execution_requires_human
BEFORE UPDATE ON live_intent
WHEN NEW.status = 'recorded_executed' AND (
  NEW.decided_by IS NULL OR trim(NEW.decided_by) = ''
  OR NEW.decided_by_kind IS NULL OR NEW.decided_by_kind <> 'human'
  OR NEW.decided_at IS NULL OR trim(NEW.decided_at) = ''
  OR NEW.approved_order_ref IS NULL OR trim(NEW.approved_order_ref) = ''
)
BEGIN SELECT RAISE(ABORT,
  'live intent requires a human approval record before execution'); END;

CREATE TRIGGER live_intent_status_transition          -- 只允许白名单迁移
BEFORE UPDATE OF status ON live_intent
WHEN NEW.status <> OLD.status AND NOT (
  (OLD.status='pending'  AND NEW.status IN ('approved','rejected','expired'))
  OR (OLD.status='approved' AND NEW.status='recorded_executed'))
BEGIN SELECT RAISE(ABORT, 'illegal live_intent status transition'); END;

CREATE TRIGGER live_intent_no_executed_insert         -- 不许直接插一条已执行
BEFORE INSERT ON live_intent WHEN NEW.status='recorded_executed'
BEGIN SELECT RAISE(ABORT, 'live intent cannot be inserted as recorded_executed'); END;

CREATE TRIGGER live_intent_payload_immutable          -- 批准后不能改单
BEFORE UPDATE ON live_intent
WHEN NEW.book<>OLD.book OR NEW.code<>OLD.code OR NEW.side<>OLD.side
  OR NEW.qty<>OLD.qty OR NEW.price_fen<>OLD.price_fen
  OR NEW.requested_by<>OLD.requested_by OR NEW.requested_at<>OLD.requested_at
  OR NEW.idempotency_key<>OLD.idempotency_key
BEGIN SELECT RAISE(ABORT, 'live intent payload is immutable'); END;

CREATE TRIGGER live_intent_no_delete                  -- 历史只增不删
BEFORE DELETE ON live_intent
BEGIN SELECT RAISE(ABORT, 'live intent history is append-only'); END;
```

### 3.9 committee_decision / committee_vote（Q4：投委会）

```sql
CREATE TABLE committee_decision (
  decision_id   TEXT PRIMARY KEY,
  topic         TEXT NOT NULL,
  book          TEXT NOT NULL DEFAULT '',
  rule          TEXT NOT NULL CHECK (rule IN ('majority','unanimous','chair')),
  members_json  TEXT NOT NULL,       -- [{"member_id","role","model"}...]
  status        TEXT NOT NULL CHECK (status IN ('open','decided')),
  result        TEXT CHECK (result IS NULL OR result IN ('approve','reject','no_quorum')),
  dissent_json  TEXT NOT NULL DEFAULT '[]',   -- 反对票/弃权的成员+票+理由
  created_by    TEXT NOT NULL, created_at TEXT NOT NULL,
  decided_at    TEXT, chair_actor TEXT
);

CREATE TABLE committee_vote (
  decision_id  TEXT NOT NULL REFERENCES committee_decision(decision_id),
  member_id    TEXT NOT NULL,
  role         TEXT NOT NULL DEFAULT '', model TEXT NOT NULL DEFAULT '',
  vote         TEXT NOT NULL CHECK (vote IN ('approve','reject','abstain')),
  rationale    TEXT NOT NULL DEFAULT '',
  created_at   TEXT NOT NULL,
  PRIMARY KEY (decision_id, member_id)
);

CREATE TRIGGER committee_vote_no_update   -- 票一投定终身
BEFORE UPDATE ON committee_vote
BEGIN SELECT RAISE(ABORT, 'committee vote is immutable once cast'); END;
CREATE TRIGGER committee_vote_no_delete
BEFORE DELETE ON committee_vote
BEGIN SELECT RAISE(ABORT, 'committee vote cannot be deleted'); END;
CREATE TRIGGER committee_decision_decided_immutable
BEFORE UPDATE ON committee_decision
WHEN OLD.status='decided' AND (NEW.status<>'decided' OR NEW.result IS NOT OLD.result
     OR NEW.dissent_json<>OLD.dissent_json OR NEW.decided_at IS NOT OLD.decided_at)
BEGIN SELECT RAISE(ABORT, 'decided committee decision is immutable'); END;
```

### 3.10 shadow_run（Q4：影子实盘逐日运行记录）

```sql
CREATE TABLE shadow_run (
  book         TEXT NOT NULL,
  trade_date   TEXT NOT NULL,                    -- YYYY-MM-DD
  status       TEXT NOT NULL CHECK (status IN ('ok','failed')),
  nav_fen      INTEGER,                          -- 金额仍是整数分；失败日为 NULL
  ret          TEXT,                             -- 定点字符串，如 -0.00050740
  prices_json  TEXT NOT NULL DEFAULT '{}',       -- {"600000":"10.00"}（定点十进制字符串）
  fills_count  INTEGER NOT NULL DEFAULT 0,
  error        TEXT NOT NULL DEFAULT '',
  created_at   TEXT NOT NULL,
  PRIMARY KEY (book, trade_date),
  CHECK (status IN ('ok','failed') AND (status='failed' OR nav_fen IS NOT NULL))
);
```

### 3.11 schedule_run（P0-1：调度器逐阶段执行记录）

```sql
CREATE TABLE schedule_run (
  run_key     TEXT PRIMARY KEY,               -- "<phase>:<trade_date>"
  phase       TEXT NOT NULL
    CHECK (phase IN ('pre_open', 'open', 'close', 'weekly', 'monthly')),
  trade_date  TEXT NOT NULL,                  -- YYYY-MM-DD
  status      TEXT NOT NULL
    CHECK (status IN ('ok', 'partial', 'failed', 'skipped')),
  detail      TEXT NOT NULL DEFAULT '',       -- 一眼能看懂的失败/跳过原因
  started_at  TEXT NOT NULL,
  finished_at TEXT,
  actor       TEXT NOT NULL DEFAULT 'scheduler',
  attempt     INTEGER NOT NULL DEFAULT 1      -- 重试 / --force 覆盖时累加
);
CREATE INDEX idx_schedule_run_date   ON schedule_run(trade_date DESC, phase);
CREATE INDEX idx_schedule_run_status ON schedule_run(status, trade_date DESC);
```

`run_key` 唯一 → **每个 phase 每天只有一行**：`ok`/`partial` 之后同一 key 再调度直接
短路（不写库、不再审计）；`failed`/`skipped` 允许下一 tick 重试并覆盖该行、`attempt += 1`；
`--force` 忽略“已成功”，同样累加 `attempt`。

### 3.12 outbox（P1：发件失败的重试队列）

```sql
CREATE TABLE outbox (
  id              INTEGER PRIMARY KEY AUTOINCREMENT,
  kind            TEXT NOT NULL CHECK(kind IN ('risk','account','model')),
  payload_json    TEXT NOT NULL,              -- 完整 inbox 信封（seq/id/at/type 已在其中）
  status          TEXT NOT NULL DEFAULT 'pending'
    CHECK(status IN ('pending','sent','failed')),
  attempts        INTEGER NOT NULL DEFAULT 0, -- 已失败次数（成功补发不增加）
  next_attempt_at TEXT NOT NULL,              -- 下一次可尝试时间（ISO-8601）
  last_error      TEXT NOT NULL DEFAULT '',   -- 最近一次失败摘要（≤500 字符）
  created_at      TEXT NOT NULL,
  updated_at      TEXT NOT NULL
);
CREATE INDEX idx_outbox_due ON outbox(status, next_attempt_at);
```

- **`payload_json` 存的是"已经分配好 seq 的完整信封"**，不是业务载荷草稿：
  补发时只调用 `inbox._append_event(kind, event)` 把同一行追加进 JSONL，
  **不重新走 `counters.inbox_seq`、不重复写 `event_emitted` 审计**。
- `kind`/`status` 是 DB CHECK 约束的枚举（与 `outbox.OUTBOX_KINDS`/`OUTBOX_STATUSES` 同源）。
- `idx_outbox_due(status, next_attempt_at)` 覆盖 flush 的唯一取数路径
  （`status='pending' AND next_attempt_at<=now`），行数再多也不会全表扫。
- 迁移：**v3 → v4**（只加表 + 索引，旧 `schedule_run`/`fill`/`audit` 数据全部保留；
  重复打开幂等，`schema_migrated` 审计只写一条）。

### 3.13 model_metric_cursor（P3：模型指标读取游标）

```sql
CREATE TABLE model_metric_cursor (
  source      TEXT PRIMARY KEY,          -- 'model_metrics:<指标文件绝对路径>'
  offset      INTEGER NOT NULL DEFAULT 0,-- 已消费的字节偏移（0 = 文件开头）
  updated_at  TEXT NOT NULL,             -- 最后一次读取时间（ISO-8601）
  last_state  TEXT NOT NULL DEFAULT '',  -- JSON: {"<strategy>|<metric>": "breach"|"recovered"}
  last_value  TEXT NOT NULL DEFAULT ''   -- JSON: {"<strategy>|<metric>": "<float 字符串>"}
);
```

- **主键按文件路径分**（`source_key(path)`）：`SC_COMPANY_MODEL_METRICS` 切换文件、
  测试传 `path=`、或多条研究流水线并行时，各自的 offset 与去重状态互不污染
  （跨文件复用同一 offset 会跳过新文件开头的行）。
- `last_state`/`last_value` **不是标量**，而是按 `strategy|metric` 索引的 JSON 对象：
  一个指标文件可以含多个策略/指标，单标量会把 A 策略的 `breach` 错用到 B 策略上。
  空串表示"还没有历史状态"（第一次见到该 pair 一定发事件）。
- 文件被截断（`offset > size`）时自动回到 0 重扫；重复状态由去重状态机吞掉。
- 迁移：**v4 → v5**（只加这一张表；旧 `outbox`/`schedule_run`/`fill`/`audit` 数据全部保留；
  重复打开幂等，`schema_migrated` 只写一条）。

---

## 4. 金额与费用口径

### 4.1 金额

- **DB：整数分**（人民币 fen）。`account.cash_fen`、`fill.*_fen`、`position.*_fen`
  等列全部 `INTEGER`；
- **API：`Decimal` 元**。入参接受 `Decimal/int/str/float`；float 先 `str` 再
  `Decimal`，杜绝 `0.1 + 0.2 != 0.3` 进入账本；
- **价格**：按 A 股最小报价单位 `0.01` 元量化（`ROUND_HALF_UP`）；超过 2 位
  小数的入参会被明确量化（README 记录，不静默截断）；
- **比例**：`Decimal` 计算，落库为定点字符串（6/8 位），不落 REAL。

### 4.2 费用（来自 `backend.workbench.protocol`，不复制数字）

买入：

```text
notional = qty × fill_price
commission  = max(notional × COMM_RATE, MIN_COMM)   # 万1.6，最低 5 元
transfer    = notional × TRANSFER_RATE              # 0.001%，双边
stamp       = 0                                     # 印花税仅卖出
slippage    = notional × SLIPPAGE_BPS_CORE / 10000  # 5bp，单边，每笔收一次
cash_delta  = -(notional + commission + transfer + slippage)
```

卖出：

```text
stamp       = notional × STAMP_RATE                 # 0.05%
cash_delta  = notional - commission - transfer - stamp - slippage
realized_pnl = cash_delta - cost_removed_fen
cost_removed_fen = round(position.cost_fen × qty / position.qty)   # 到分
```

- 佣金/过户费/印花税与协议 `fee_components` **逐分一致**（测试直接对照断言）；
- 协议中滑点是“逐笔不取整”的 float；本账本为保持整数分不变量，把**每笔滑点
  量化到分**（`ROUND_HALF_UP`），单笔偏差 ≤ 0.005 元。这是唯一有意的口径偏差；
- 持仓成本 `cost_fen` 含买入费用与滑点，因此 `nav = cash + Σ(qty × last_price)`
  在买入瞬间会因费用而低于本金（这是真实成本，不是 bug）。

---

## 5. 状态机与幂等

### 5.1 book

```text
research ──(不允许 intent/fill)
paper / shadow ──> 可开账户、可提交意向、可纸面成交
live ──> 只能提交 live 订单意向（人审队列）；不能纸面记账（book_not_paper）
retired ──> 不可新增意向/成交（历史保留）
```

`book` 未注册 → `book_not_registered`；已注册但非 paper/shadow → `book_not_paper`；
live 意向要求 `state='live'` → 否则 `book_not_live`；影子实盘要求 `state='shadow'`
→ 否则 `book_not_shadow`。

### 5.2 order intent

```text
submit_intent ──> pending ──execute_intent──> filled
                     │
                     └─ 重复 execute / 非 pending → intent_not_pending（不会二次记账）
```

- `(book, idempotency_key)` 唯一：重复提交返回既有 intent（载荷不同只记 warning，
  仍按幂等语义返回既有记录）；
- **intent 不做资金/持仓校验**：它是“意向”，成交时才校验现金/持仓并拒绝
  （`insufficient_cash` / `insufficient_position`），这样拒单原因可被回放；
- 成交用 `fill.intent_id UNIQUE` + 事务内二次状态检查双重防重。

### 5.3 evidence

```text
record(v1) ──retract──> retracted（同一行，保留 summary/run_id/manifest_hash）
                                   │
                                   └─record(v2)（必须“先撤后改”）
```

- 同一 hypothesis 已有未撤回版本时，`record` 新内容 → `evidence_conflict`；
- 完全相同内容重复 `record` → 返回既有行（幂等，不升版本）；
- `retract` 重复调用幂等，不新增行/审计。

### 5.4 live 订单意向（Q4）

```text
                submit（只创建，绝不执行；同 (book,idempotency_key) 幂等）
                     │
                     ▼
                  pending ──approve(human, confirmed=True)──> approved ──record_execution──> recorded_executed
                     │                                            │  (只登记券商侧已执行，不下单)
                     ├──reject(human, confirmed=True)──> rejected │
                     └──expire(system 或 human)───────> expired   │
                                                                  └─重复记录同 order_ref 幂等；
                                                                    不同 order_ref → live_intent_already_executed
```

- `book.state` 必须是 `live`（否则 `book_not_live`；未注册 → `book_not_registered`）；
- `qty` 必须 100 的整数倍、`price>0`、`reason` 必填；
- `approve` / `reject` 的 `actor_kind` **必填**：`system` → `human_required`；
  缺 `confirmed=True` → `confirmation_required`；
- 只有 `pending` 可决定；已达成目标状态（且有证据）时重复调用幂等返回；
  绕过 API 改出来的“空壳 approved”不算已批准（`live_intent_not_pending`，
  detail.reason=`inconsistent_state`）；
- `unauthorized_executions()`：`recorded_executed` 但缺人类批准记录的行数，**恒为 0**
  （API + 触发器双重保证）。

### 5.5 投委会（Q4）

```text
open_decision(members, rule) ──> open ──vote(成员, 一票定终身)──> open ──finalize(actor_kind)──> decided
                                                                                     │
                                                       result ∈ approve / reject / no_quorum
```

规则（`committee.result_of` / `tally_of`，finalize 与 summary 共用）：

| rule | 判定 |
|---|---|
| `majority` | 参与票数 ≥ `ceil(成员数/2)` 才有效；`赞成 > 反对`（弃权不计）→ approve，否则 reject；参与不足 → `no_quorum` |
| `unanimous` | 全部成员赞成且 ≥2 票 → approve；参与 <2 票 → `no_quorum`；其余 → reject（至少 2 名成员才能开） |
| `chair` | 必须 `actor_kind='human'`（否则 `human_required`）；≥1 票且 `赞成 ≥ 反对`（且至少 1 赞成）→ approve；0 票 → `no_quorum`；其余 reject；`chair_actor` 记录签署人 |

- 成员必须在名单内（`not_committee_member`）、decision 必须 open
  （`committee_not_open`）、票不可重复（`duplicate_vote`，DB 触发器也禁止改票/删票）；
- `reject` / `abstain` 必须写 `rationale`（分歧留痕）；
- `dissent_json` 落所有非赞成票（成员/票/理由/role/model）；
- finalize 幂等（重复调用返回同一结果，不重复审计）；已 decided 的决策不可改
  `result` / `dissent_json` / `decided_at`（触发器）；
- live intent 的 `evidence_refs` 可写 `committee:<decision_id>`：决策必须
  `decided` 且 `approve`，否则 `submit` 拒绝（`committee_not_approved`，
  detail.reason ∈ `not_found` / `open` / `reject` / `no_quorum`）。

### 5.6 影子实盘（Q4）

```text
run_shadow_day(book, date, weights, codes)
  ├─ book.state 必须 'shadow'（否则 book_not_shadow）
  ├─ 读真实收盘价（prices.close_prices；缺任一所需 code → missing_price，整日不落账）
  ├─ weights 给定 → 按目标权重建/调仓（先卖后买；买单受现金约束；note 标 shadow:）
  ├─ paper.end_of_day（真实收盘价重估；account-paper eod 事件照常发）
  └─ 写 shadow_run(status='ok') + 审计 shadow_day_booked

run_shadow_range(dates, weights_fn, stop_on_error=False)
  └─ 逐日调用；单日失败写 shadow_run(status='failed') + 审计 shadow_day_failed 后继续
```

- `weights` 是**完整目标组合**：不在 `weights` 里的持仓会被卖到 0（避免漏传 code
  留下旧仓位）；合计 ≤ 1（不允许杠杆）；`None` 表示当日只重估不调仓；
- `weights_fn` 可以是 `callable(date) -> weights`（逐日目标）或常量 Mapping；
- 日期会归一为 `YYYY-MM-DD` 并**升序**执行（`account_day.prev_nav` 语义要求）；
- 失败日不覆盖已成功的同日记录（`ON CONFLICT DO NOTHING` + 仅更新 failed 行）。

### 5.7 经营调度器 + 交易日历（P0-1）

`cadence`（DSH 运行时 `company.cadence`）现在是**有消费者**的：调度器把
`{id, phase, at, rule, enabled}` 变成真正会跑的公司业务。

**phase → 动作 → 门控**

| phase | 动作（按顺序） | 门控 |
|---|---|---|
| `pre_open` | `expire_live_intents`（pending 超过 TTL → `expired`，幂等）+ `risk_assess` | 当天是交易日 |
| `open` | `risk_assess`（默认表**不排** open 条目；运行时显式配了才跑） | 当天是交易日 |
| `close` | `eod_paper`（state=paper 且有账户的簿，真实收盘价）→ `eod_shadow`（state=shadow，`weights=None` 只重估不调仓）→ `risk_assess` → `expire_live_intents` → **`model_sync`（P3-b，先产出）** → **`model_check`（P3，再消费）** | 当天是交易日 |
| `weekly` | 写 `<db parent>/reports/weekly-<date>.json` + 审计 `weekly_report` | 交易日 **且** 周五（`weekday()==4`） |
| `monthly` | 写 `<db parent>/reports/monthly-<YYYY-MM>.json` + 审计 `monthly_report` | 本月最后一个交易日 |

- **live 意向过期**：`pre_open`/`close` 都会扫 `status='pending'` 的 live 意向，
  `requested_at` 超过 TTL（默认 24h，`SC_COMPANY_LIVE_INTENT_TTL_HOURS` 可覆盖）的逐条
  `LiveIntentBook.expire(intent_id, actor="scheduler", note=..., actor_kind="system",
  confirmed=True)`。注意 `live.py::_decide` 对所有决定都要求 `confirmed=True`，所以
  这里必须显式传（不是绕过人审：`expire` 是唯一允许 system 发起、且只作用于 pending
  的状态迁移；重复调用幂等，不会重复审计；并发被人批准时报 `live_intent_not_pending`
  会被当作“已处理”而不算失败）。
- **cadence 来源**：`GET <runtime>/orchestrator/api/settings`（header
  `x-orchestrator-request: 1`，超时 1.5s，只取 `blocks.company.value.cadence` 里
  `enabled` 且 `phase ∈ {pre_open,open,close,weekly,monthly}`、`at` 合法 `HH:MM` 的条目，
  按 phase 分组；读失败/超时/无运行时 → **UX 默认表**：`pre_open 08:30`、`close 15:05`、
  `weekly 周五 15:30`、`monthly 月末交易日 15:30`、`open` 不排。失败只记 **debug**，
  不刷错误日志；结果缓存 300s（`refresh()` 强刷）。运行时成功返回但 `cadence` 为空数组时
  也回退默认表（空数组是 schema 默认值 = “还没配”，要停某相位请 `enabled: false`；
  需要“空即不跑”的严格语义用 `CadenceProvider(empty_falls_back=False)`）。
- **门控 = 交易所日历优先（2026-11 升级）**：`is_trading_day` 默认读
  `data/trade_calendar.json`（JSON 数组，元素 `YYYY-MM-DD`，已剔除周末/节假日；
  `SC_TRADE_CALENDAR` 可覆盖；仓库文件覆盖 1990-12-19 ~ 2026-12-31）。文件缺失/坏
  JSON/空数组 → warning + 回退“工作日且当天 `kline.db` 有 K 线”的旧逻辑；
  `fallback_to_prices=False` 时 fail-closed（所有日期按非交易日）。日历覆盖范围外
  （<1990 或 >2026-12-31）→ `False` 且只 warning 一次。**兼容**：显式注入
  `price_source` 且不传 `calendar_path` 时仍是旧行情语义（既有调用/测试不变）。
  `pre_open 08:30` 不再依赖当天行情落库；`close 15:05` 仍建议等收盘数据落库（EOD
  需要收盘价），缺价的簿记 `partial`，不会用旧价假装当日。
- **`at` 是“最早时间”，不是“固定时刻”**：tick 到点即尝试执行；门控 `skipped` 会在
  后续 tick 重试。注意日历模式下 `close` 门控不再等行情落库：15:05 时当日收盘价若还没
  入库，EOD 会缺价记 `partial`，且当天**不会**自动重试（需 `--force`）。生产部署应把
  `close` 排在数据管线之后，或接受 `partial` + 手工补跑。
- **整体状态**：`ok`（全部动作成功/无工作）、`partial`（有 book 缺价/被跳过，其余继续）、
  `failed`（有动作失败且没有任何成功步骤）、`skipped`（门控不通过或幂等短路）。
  `detail` 里写 `action: ok=/skipped=/failed=` 计数 + 聚合动作细节 + `issues=[...]`。
- **选簿口径**：`eod_paper` 只选 `state='paper'` 且有纸面账户的簿；`eod_shadow` 只选
  `state='shadow'` 且有账户的簿；`risk_assess` 选**所有非 retired 且有账户**的簿
  （没有账户的簿会 `account_not_found`，记为 `ignored:no_account` 而不是失败）。
  `retired`/状态不符的簿一律不选，也不影响整体状态。
- **缺价**：`MissingPriceError` 只影响该 book（`skipped`，其余 book 继续）；影子簿的失败日
  仍按 Q4 语义写 `shadow_run(status='failed')` + `shadow_day_failed` 审计。
- **幂等**：`run_key = "<phase>:<trade_date>"`；`ok`/`partial` 后再调返回 `skipped`
  （`executed=False`，不写库不再审计）；`failed`/`skipped` 会重试（覆盖行 + `attempt+1`）；
  `--force` 忽略“已执行”。**`partial` 也算成功**：某簿缺价被跳过后当天不再自动重试，
  需要补跑请 `--once --phase close --date <date> --force`。
- **审计**：每次实际执行/门控跳过写一行 `schedule_run` 审计
  （`actor="scheduler"`、`object_type="schedule"`、`object_id=run_key`、payload 含
  phase/status/attempt/detail 摘要/report 路径）；周/月报额外写 `weekly_report` /
  `monthly_report`。非交易日等门控跳过**每天每相位只记一次**（`skipped` 行），不会刷屏。
- **报表**：`<db parent>/reports/`（`Scheduler(report_dir=...)` 可覆盖），原子写
  （`.tmp` + `os.replace`）。内容：`books`（每簿 nav/cash/market_value/持仓数/last_eod_date，
  金额同时给整数分）、`risk`（最近 20 条事件 + by_level/by_kind）、`evidence`
  （total + by_state）、`live`（`LiveIntentBook.counts()`，含 `unauthorized`）、
  `audit`（条数 + 最近 10 条）。周报文件名按交易日、月报按 `YYYY-MM`（同月重跑覆盖）。
- **只读数据**：交易日历只读 `data/trade_calendar.json`；回退与 EOD 复用
  `shadow.RealPrices`（`mode=ro`，不建 sidecar，`SC_KLINE_DB` 可覆盖），调度器与 EOD
  共用同一个只读连接；本包仍然**不写**任何行情库或日历文件。
- **P1：每轮先补发 outbox**。`run_due`/`run_phase` 开头先 `outbox.flush`（`print_due`/
  `--dry-run` **不** flush）；即使今天没有任何 phase 到点，`run_due` 也会把待发事件送达。
  本次有动作（`sent`/`failed`）或仍有存量时，`schedule_run.detail` 末尾追加
  `outbox: sent=N pending=M`（失败数 >0 时再加 ` failed=K`）；没有动作时**不加**，不污染原有 detail。
- **P1：状态告警**（best-effort，失败只写日志）：`failed` → `SCHEDULE_FAILED`（error）、
  `partial` → `SCHEDULE_PARTIAL`（warn）；`ok`/`skipped` 与周/月报成功**不告警**；
  `expire_live_intents` 实际过期 >0 张 → `LIVE_INTENT_EXPIRED`（info）。告警按
  `key="<phase>:<trade_date>"` 节流 300s，30s 一次的 tick 不会刷屏。
- **P3：close 末尾 `model_check`**：消费 `<db parent>/model_metrics.jsonl`
  （`SC_COMPANY_MODEL_METRICS` 可覆盖），把新指标转发成 `model-monitor` 事件（见 §5.9）。
  `detail` 固定追加 `model_check: read=N emitted=M skipped=K offset=B`
  （feed 缺失再加 `missing=true`；单条发件失败只加 `errors=n`）。
  **失败只记 issue**：`model_check` 抛错 → step `failed` → 整体 `partial`，
  不影响 EOD/风控/过期扫描；feed 缺失是**正常情况**（`ok` + `missing=true`）。
  `Scheduler.check_models(now=None)` 可单独调用；CLI `--check-models` 立即跑一次。
- **P3-b：close 里先 `model_sync`（工作台 → feed）再 `model_check`（feed → 事件）**。
  `model_sync` 只读 `data/workbench.db`（`SC_WORKBENCH_DB` 可覆盖），把最近
  `max_runs=50` 个已完成 run 的指标写成 feed 行；幂等状态在
  `<db parent>/model_metrics_sync_state.json`（`SC_MODEL_METRICS_STATE` 可覆盖）。
  `detail` 固定追加 `model_sync: runs=N emitted=M skipped=K`
  （工作台缺失再加 `missing=true`；审计失败只加 `errors=n`）。
  **失败只记 issue**：`model_sync` 抛错 → step `failed` → 整体 `partial`，
  `model_check` 仍会照常消费已有 feed。`Scheduler.sync_models(now=None,
  *, workbench_db=None)` 可单独调用；CLI `--sync-model-metrics [--workbench-db PATH]`
  立即跑一次（见 §5.9.1）。

```powershell
# 只打印（不执行）：今天每个 phase 的门控 / 已执行状态 / 到点项
C:\Python314\python.exe -m backend.company.scheduler --print-due --db data\company.db
# 立即跑一次（--date 补跑某天、--force 忽略已执行）
C:\Python314\python.exe -m backend.company.scheduler --once --phase close --date 2026-11-03 --force
# 只补发 outbox（打印 sent/pending；可与 --once/--print-due 同用）
C:\Python314\python.exe -m backend.company.scheduler --flush-outbox --db data\company.db
# 看 outbox：failed/pending 计数 + 行摘要（不补发）
C:\Python314\python.exe -m backend.company.scheduler --outbox-list --db data\company.db
# 终态重放：failed → pending（attempts=0）→ 立即补发；--id 可重复
C:\Python314\python.exe -m backend.company.scheduler --outbox-replay --db data\company.db
C:\Python314\python.exe -m backend.company.scheduler --outbox-replay --id 12 --id 15 --db data\company.db
# 立即消费一次模型指标 feed（不跑 phase）
C:\Python314\python.exe -m backend.company.scheduler --check-models --db data\company.db
# 立即把工作台已完成 run 的指标同步进 feed（不跑 phase；默认 data\workbench.db）
C:\Python314\python.exe -m backend.company.scheduler --sync-model-metrics --db data\company.db
C:\Python314\python.exe -m backend.company.scheduler --sync-model-metrics --workbench-db D:\tmp\workbench.db --db D:\tmp\company.db
# 常驻（默认 30s；SC_COMPANY_SCHEDULER_INTERVAL 可覆盖；Ctrl+C 退出）
C:\Python314\python.exe -m backend.company.scheduler --loop
```

**Flask 接线（给 Lead）**：`scheduler.start_background(...)` 幂等启动 daemon 线程
（已在跑返回 `None`）、`scheduler.stop_background(timeout=5.0)` 停止、
`scheduler.scheduler_thread_alive()` 读数。**只应在 `create_app()` 里启动一次**，且不要
在 Flask debug reloader 的两个进程里各起一个（`use_reloader=False`，或用
`scheduler_thread_alive()` 守卫）；跨进程请只让一个 owner 起线程（CLI `--loop` 与
Flask 线程不要同时开）。线程内异常只记日志、不会杀死线程；`SIGINT`/进程退出时
`stop_background()` 会关闭 scheduler 与只读行情连接（不关调用方传入的 db/calendar）。

### 5.8 发件 outbox（P1：写失败不丢 + 补发语义）

**问题**：inbox 的三类 JSONL 是 DSH Source 的唯一输入；写文件失败（磁盘满/权限/IO）
过去只抛 `InboxWriteError`，事件就丢了。风控还有 1 小时去重窗口（`risk_state`），
漏一次等于永久漏报。

**状态机**：

```text
                    enqueue（inbox 写文件失败时自动调用）
                                  │
                                  ▼
   ┌─────────────────────────> pending ──flush 成功──> sent    （终态，不再重发）
   │                              │  │
   │    flush 失败 attempts+1     │  └──attempts>=10──> failed （终态，发 OUTBOX_FAILED 告警）
   └──next_attempt_at=now+min(300,30*attempts) 秒
```

**恢复语义（必须知道）**：

1. **at-least-once，绝不丢**：`_append_event` 失败 → `outbox.enqueue` 落 pending →
   原异常照旧抛给调用方（paper 记 `emitted=False`、risk 记 `seq=None`）；
   调度器下一轮 `flush` 按**原 seq/id** 补写同一行。
2. **补发不重新分配 seq**：信封在首次 `_build_event` 时已分配 `seq`/`id` 并写了
   `event_emitted` 审计；补发只追加文件，因此 Source 看到的编号与"一次成功"完全一致
   （测试直接断言 `_append_event(event)` 与 `_append_event(envelope)` 字节相同）。
3. **幂等 + 并发安全**：每条在 `BEGIN IMMEDIATE` 事务里重读行状态（`status='pending'`
   且 `next_attempt_at<=now` 才处理），两个进程同时 flush 也只会写一次；
   `sent` 永不重发；重复调用 `flush` 是安全的。
4. **退避**：第 n 次失败后等 `min(300, 30×n)` 秒（30/60/90/…/270），
   `attempts>=10` 转 `failed` 并发 `OUTBOX_FAILED`（error）告警，
   之后**不再自动重试**（P3 起用 `--outbox-replay` / `replay_failed` 人工重放，见下）。
5. **崩溃窗口**：先写 JSONL 再标 `sent`；两步之间崩溃会重发同一条（`seq` 相同）。
   Source 若按 `seq` 游标推进需容忍"同一 seq 读到两次"；按 `id` 去重最稳。
   （这是有意的 at-least-once 取舍——宁可重复一条，不可丢一条。）
6. **重启可恢复**：pending 在 SQLite 里，进程/机器重启后 `--flush-outbox` 或下一次
   `run_due` 会继续补发（测试覆盖"关闭连接后重开仍能 flush"）。

**入队来源**（自动，无需业务代码改动）：

| 事件 | 触发点 | 失败后 |
|---|---|---|
| `risk.*` | `RiskEngine.evaluate_and_emit` | 事件在 outbox；同时发 `RISK_EMIT_FAILED`（error） |
| `account.fill/reject/eod` | `PaperAccount._emit_safely` | 事件在 outbox；EOD 返回 `emitted=False`（账本已提交） |
| `model.*` | **P3** `model_monitor.check`（close phase） | 事件在 outbox；单条失败记 `check()["errors"]`（指标本身仍由外部计算） |

> 注意：`paper.end_of_day` **原有的**"同价重跑补发"逻辑仍然存在
> （`event_seq IS NULL` 时不再走幂等短路）。若 EOD 失败后既被重跑、又被 outbox 补发，
> 同一天会有两条 `account.eod`（`thread` 相同、`seq` 不同）。Source 按 thread 归并即可；
> 不想重复就只依赖 outbox，不要重跑 EOD。

**P3：终态重放（`failed` → `pending` → 立即 flush）**

```text
failed ──replay_failed（人工/CLI）──> pending（attempts=0, next_attempt_at=now）
                                          │
                                          └──flush：成功 → sent；再失败 → attempts=1 继续退避
```

- `list_failed(db)` 返回全部 failed 行摘要（含信封 `event_id`/`seq`、`attempts`、
  `last_error`）；`replay_failed(db, inbox=None, *, ids=None, now=None)` 逐个在
  `BEGIN IMMEDIATE` 里重读（并发安全），重置 `status='pending'`、`attempts=0`、
  `last_error=''`、`next_attempt_at=now`，写一条 `outbox_replayed` 审计，
  然后**立即** flush（按原 `seq/id` 补写，不重新分配 seq）。
- `ids` 可选（int / 数字字符串；不存在的 id 静默跳过）；返回
  `{replayed, sent, pending, failed, errors}`：`replayed` 是真正重置的行数，
  `sent` 是**这些行里**补发成功的条数，`pending` 是 flush 后全局 pending 存量。
- **重放不保证成功**：写盘仍然坏着时，行会以 `attempts=1` 留在 pending 继续退避；
  反复 `--outbox-replay` 是幂等的（只处理 failed 行）。
- 审计：`outbox_replayed`（`actor="outbox"`、`object_id=outbox.id`，payload 只存
  kind/attempts/`seq`/`event_id`/`payload_sha256`/`previous_attempts`，不存事件原文）。

---

### 5.9 模型指标 feed（P3/P3-b：`model-monitor` Source 的数据源）

**问题**：P1 之前 `inbox.emit_model_event` 只有出口，本包不计算 IC/衰减/漂移，
调度器也不产生事件 → `model-monitor` Source 永远读不到数据、工单永远不产生。

**边界**：模型指标是研究线（研究流水线 / 工作台）的产物，公司层**只消费、不计算**。
把 IC 计算塞进公司包会让业务事实层依赖模型权重与行情，违背"纯标准库、可离线"约束。

**feed 的两个来源**：

1. **工作台同步**（P3-b，本包 `model_metrics_source.sync`）：只读
   `data/workbench.db` 的 `run`/`run_metric`，把已完成 run 的指标搬成 feed 行
   （见 §5.9.1）；
2. **外部研究流水线**：自己算好 IC/衰减/漂移后**直接追加**本文件
   （本包不提供写接口，只约定下面的 schema 与追加语义）。

**输入文件**（一行一条 JSON；默认 `<db parent>/model_metrics.jsonl`，
`SC_COMPANY_MODEL_METRICS` 可覆盖；文件不存在**不是错误**，只是没有新指标）：

```json
{"id":"m1","at":"2026-11-04T15:10:00+08:00","strategy":"S-REV","metric":"ic",
 "value":0.008,"threshold":0.02,"state":"breach","detail":"IC 低于阈值"}
```

| 字段 | 必需 | 说明 |
|---|---|---|
| `id` | ✓ | 生产方内唯一（保留到事件的 `feed_id`；inbox 信封 `id` 仍是全局 `model-<seq>`） |
| `at` | ✓ | ISO-8601（本地时区）；写进事件 `at` |
| `strategy` | ✓ | 策略 id（≤200 字符）；事件 `thread=model:<strategy>:<metric>` |
| `metric` | ✓ | `ic` / `decay` / `drift` / `live_backtest_gap`（未知 → 跳过该行） |
| `value` / `threshold` | ✓ | number（有限浮点；`value` 与阈值的关系由生产方决定） |
| `state` | ✓ | `breach` / `recovered`（其它值 → 跳过该行） |
| `detail` | ✗ | 中文说明（≤2000 字符，写进事件 `detail`） |
| `seq` | ✗ | 生产方序号，保留到 `feed_seq`（不覆盖 inbox 全局 `seq`） |

**容错**：

- 坏行（非法 JSON / 非对象 / 缺必需字段 / 未知 metric / 非法 state / 非数字 value）
  **跳过并计数**，不影响同一文件其它行；
- 文件末尾没有换行符的最后一段视为"生产方还没写完"，**不消费**（下次再读），
  避免解析半截 JSON 后丢行；
- 文件被截断/重写（offset > size）→ 自动从 0 重扫；重复状态由状态机吞掉。

**状态机 / 去重**（按 `(strategy, metric)` 独立）：

| 上次状态 | 本次 | 是否发事件 |
|---|---|---|
| 无（第一次见） | `breach` | ✓（告警 warn） |
| 无 | `recovered` | ✓（告警 info） |
| `breach` | `breach`，value **更差**（离阈值更远） | ✓（告警 error） |
| `breach` | `breach`，value 相同/改善 | ✗ |
| `breach` | `recovered` | ✓（告警 info） |
| `recovered` | `recovered` | ✗ |
| 任意 | 其它 state（已在校验阶段丢弃） | — |

- **更差**的方向按 metric 语义：`ic`/`decay` 越低越差（`threshold - value` 变大），
  `drift`/`live_backtest_gap` 越高越差（`value - threshold` 变大）；浮点容差 `1e-12`。
- 最近状态按 `strategy|metric` 存进 `model_metric_cursor.last_state/last_value`
  （JSON 对象，schema v5），**重启后仍然生效**。
- `check()` 返回 `{read, emitted, skipped, offset}`（`skipped` = 坏行 + 去重 + 发件失败）；
  文件缺失时额外 `missing: true` 且 `offset: 0`，不报错。

**告警**（best-effort；`alerts.emit` 永不抛，发不出去不影响事件与游标）：

| 事件 | 级别 | 告警码 |
|---|---|---|
| 首次 `breach` / 从 `recovered` 再越界 | `warn` | `MODEL_METRIC_BREACH` |
| 同一 `breach` 恶化 | `error` | `MODEL_METRIC_BREACH` |
| `recovered` | `info` | `MODEL_METRIC_RECOVERED` |

告警 `key="<strategy>:<metric>"`、`throttle_seconds=0`（状态机已经去重，
再叠加 5 分钟节流会吞掉"恶化"）；`extra` 带 strategy/metric/state/value/threshold/feed_id/feed。

**为什么告警级别不是一律 error**：首次越界通常已由 `breach` 事件本身开单，
`warn` 是"知道一下"；同一指标继续恶化才需要升级（`error` 提醒人工止损/下线策略）。

#### 5.9.1 工作台同步（P3-b：`model_metrics_source.sync`）

工作台回测（`backend/workbench`）已把每次运行的指标落在 `data/workbench.db`：
`run(run_id, kind, status, strategy_version, params_json, created_at, finished_at, ...)`
+ `run_metric(run_id, name, segment, value, definition_version)`。本包**不计算**这些
指标，只把“已完成 run”的行搬进 feed：

```python
from backend.company import model_metrics_source

model_metrics_source.sync(db, *, workbench_db=None, feed_path=None,
                          metric_map=None, thresholds=None, max_runs=50, now=None)
# → {"runs": n, "emitted": m, "skipped": k, "missing": bool,
#    "feed": path, "state": path}（审计失败时额外 errors=[...]）
model_metrics_source.sync_feed_path(db)   # 与 model_monitor.default_path 同源
model_metrics_source.workbench_path()     # SC_WORKBENCH_DB → <repo>/data/workbench.db
model_metrics_source.state_path(db)       # SC_MODEL_METRICS_STATE → <db parent>/...
```

- **只读打开**：`file:...?mode=ro` + `PRAGMA query_only=ON`；文件不存在 →
  `{"runs":0,"emitted":0,"skipped":0,"missing":true}`（**不抛**）。WAL 边车无法
  创建时退回 `mode=ro&immutable=1`；本包**不写** `workbench.db`。
- **run 过滤**：`status IN ('finished','done','succeeded')`（大小写不敏感），
  按 `COALESCE(finished_at, created_at) DESC, run_id DESC` 取最近 `max_runs` 个；
  两个时间列都缺失时退回 `run_id` 排序。
- **指标名**：小写、`-`→`_`、去空白、剥掉 `strategy.` 策略前缀后与别名表精确匹配；
  同一 run 同一指标命中多个名字时取**别名顺序**第一个；同名多 `segment` 时优先
  `overall` → `all` → 空串，否则取第一行。一个 run 同一指标只产出一行。
- **state**：`ic`（higher_better）`value < threshold` → `breach`，其余
  （lower_better）`value > threshold` → `breach`，相等算 `recovered`；
  `value` 非有限数字 → 跳过该指标。
- **feed 行**：`id=wb:<run_id>:<metric>`、`at=finished_at`（归一 ISO；缺失用 `now`）、
  `strategy=strategy_version → params_json.strategy → kind → "unknown"`、
  `detail="workbench run <run_id> (<kind>)"`；只追加，旧行不覆盖。

| metric | 默认 name 别名（归一化后） | 方向 | 默认阈值 |
|---|---|---|---|
| `ic` | `ic` / `ic_mean` / `rank_ic` / `ic_ir` | higher_better | 0.02 |
| `decay` | `ic_decay` / `decay` / `half_life_decay` | lower_better | 0.20 |
| `drift` | `drift` / `psi` / `feature_drift` | lower_better | 0.10 |
| `live_backtest_gap` | `live_backtest_gap` / `gap` / `live_vs_backtest_gap` | lower_better | 0.10 |

`metric_map` / `thresholds` 按 metric 键覆盖默认值（空别名列表 = 禁用该指标；
非法阈值忽略）。名字/segment 的简化见 §10.5。

**幂等语义**（状态文件 `<db parent>/model_metrics_sync_state.json`，
`SC_MODEL_METRICS_STATE` 可覆盖；同目录 `.tmp` + `os.replace` 原子写）：

- 每个 `strategy|metric` 只保留**最近一次成功写入**的 `feed_id`、`run_id`、
  `at` 与排序键 `order=[时间, run_id]`；
- 同一 `feed_id` 不再追加；候选不比已写入的新（例如缩小 `max_runs` 后回看到旧 run）
  也不追加；只有更新的 run 才产生新行；
- 状态文件缺失/损坏/`feed` 路径不匹配 → 当空状态重同步（可能重发一遍，消费端按
  `strategy|metric` 状态机去重）；
- 状态写失败/进程中断 → 下次可能重复追加（feed 是"至少一次"语义，宁可重复不丢行）；
- `emitted>0` 时写一条公司审计 `action="model_metrics_sync"`
  （`actor="model_metrics_source"`；payload 只有 runs/emitted/skipped/feed/pairs 摘要）。

**边界**：工作台 runner 默认只落 `strategy.<绩效指标>`（total_return/annualized/...），
**没有 IC/衰减/漂移**；只有研究侧写成 `strategy.ic` / `strategy.ic_decay` 这类名字
才会命中默认表（`strategy.` 前缀会被剥掉，`bench.*` 不参与映射）。
默认别名表匹配不到时 `emitted=0`（正常，不是故障）。研究侧要么按上面的名字写
`run_metric`，要么用 `metric_map=` 覆盖，要么继续由外部流水线直接写 feed。

### 5.10 人工决策闭环（P6-1）：回答 `attention` 回复

DSH 工单在等人决定时会回一条 `kind="attention"` 的 `replies.jsonl` 行；驾驶舱回答后，
本包把答案写进同目录的 `human-chat.jsonl`，`human-chat` Source 的 `repliesTo` 按
`reply_to` 指回原行，工单从 `person/answer` 阶段继续。

```
POST /api/company/replies/human   body {reply_to, text, sender?, sender_name?}   # 桌面通道
GET  /api/company/replies/human?limit=50                                        # 只读
```

**判定顺序（`human_replies.append_human_reply`）**

| 步骤 | 判据 | 失败 |
|---|---|---|
| 入参 | `reply_to` 非空 ≤200；`text` strip 后 1..4000；`sender` ≤100 | `ValidationError` → 400 |
| 找原回复 | 在 `replies.jsonl` **尾窗**（末尾 512KB，与 `/replies` 同口径）里按 `id` 找 | `unknown_reply` → 400 |
| 类型闸门 | 原回复 `kind == "attention"`（缺 `kind` 的旧行与其它值一律拒绝；`kind=None` 可关） | `not_attention` → 400 |
| 幂等 | `human-chat.jsonl` 已有同 `reply_to` 的行（**全文件**扫描） | `AlreadyAnsweredError` → 409，`detail.item` 是已有行 |
| 写盘 | `_inbox.lock` 内**复查一次**幂等 → `O_APPEND` 单次 write + fsync | `InboxWriteError` → 503（可重试） |
| 审计 | 追加成功后写一条 `human_reply` | DB 故障 → 503 |

**为什么复查在锁内**：两个并发回答只允许写一行。`_append_guarded` 在同一把
`_inbox.lock`（与 `CompanyInbox` 共用的目录级锁）里做"复查 + 追加"，第二个请求
必然看到第一行并拿 409；`msvcrt` 的锁不可重入，所以 `inbox._write_locked` 把
"已持锁的单次写入"拆出来给本模块复用。

**为什么先写文件后写审计**：人工回答没有 outbox 兜底（由人重试），所以宁可
"行在、审计失败"，也不写一条"审计说答了、文件里没有"的记录。写盘失败会消耗一个
`seq`（与 inbox 的"空洞但绝不重复"同语义）。

**行格式**（`human-chat.jsonl`，与 fork 的 `HumanChatEventSchema` 逐字段对齐；
`z.looseObject` 允许额外字段，本包不写多余字段）：

| 字段 | 类型 | 说明 |
|---|---|---|
| `seq` | int ≥ 0 | 全局 `inbox_seq`（与 risk/account/model 共享，天然单调） |
| `id` | str | `human-<seq>-<ts_ms>`；Source 用它派生 Trigger id |
| `at` | str | **UTC** ISO-8601（毫秒），如 `2026-11-04T05:06:07.890+00:00` |
| `conversation` | str | 原回复的 `conversation`（缺时按 thread key 去掉 `<source>:` 前缀回退） |
| `sender` / `sender_name` | str | 默认 `desktop` / `公司驾驶舱`；`sender_name` 空白时**不写该字段** |
| `text` | str | 回答正文（strip 后 1..4000 字符） |
| `addressed` | bool | 恒 `true`（人在回答 = 明确 @ 智能体） |
| `reply_to` | str | 原 `replies.jsonl` 行的 `id`（Source 用它把答案接回工单） |
| `thread` | str? | 原回复的 `thread`（完整线程 key，如 `risk-monitor:risk:alpha:concentration`），缺则不写 |
| `ticket_id` | str? | 原回复的 `ticket_id`，缺则不写 |

真实样例：

```json
{"seq":7,"id":"human-7-1793773567890","at":"2026-11-04T05:06:07.890+00:00",
 "conversation":"risk:alpha:concentration","sender":"desktop","sender_name":"公司驾驶舱",
 "text":"减到 60%，明天开盘执行","addressed":true,"reply_to":"reply-abc",
 "thread":"risk-monitor:risk:alpha:concentration","ticket_id":"T-7"}
```

审计：`action="human_reply"`、`actor=sender`、`object_type="human_chat"`、
`object_id=<行 id>`；payload 含 `reply_to / inbox_line_id / text_sha256 / kind /
seq / conversation / thread / file`（审计只落摘要，见 §6）。

---

## 6. 审计契约

- **只追加**：`AuditLog` 没有 update/delete API；DB 触发器直接 ABORT。
- **payload 只存摘要**：`payload_sha256`（sha256）+ `payload_bytes`，不存原文。
  备注/原因/摘要等文本的原文留在业务表（如 `order_intent.note`），审计只存哈希。
- **哈希链**：`entry_hash = sha256(canonical_json(ts, actor, action, object_type,
  object_id, payload_sha256, payload_bytes, prev_hash))`，`prev_hash` 指向上一条；
  `verify_chain()` 从头重算，篡改一行即失败。
- **同事务**：审计与业务写共享同一 SQLite 事务；业务回滚审计一起回滚。
- 摘要只保证完整性，不保证保密性：**禁止**把凭据/密钥放进 payload。

已覆盖的 action：`book_registered`、`book_updated`、`book_state_changed`、
`book_limits_set`、`account_opened`、`intent_submitted`、`intent_filled`、
`account_eod`、`risk_event`、`evidence_recorded`、`evidence_retracted`、
`event_emitted`；Q4 新增 `schema_migrated`、`live_intent_submitted`、
`live_intent_approved`、`live_intent_rejected`、`live_intent_expired`、
`live_execution_recorded`、`committee_opened`、`committee_vote_cast`、
`committee_finalized`、`shadow_day_booked`、`shadow_day_failed`；
**P0-1 新增** `schedule_run`（每次 phase 执行/门控跳过一条，`object_id=run_key`）、
`weekly_report`、`monthly_report`（`object_type="report"`，`object_id=文件名`）。
**P1 新增** `outbox_enqueued`（`actor="outbox"`、`object_id=outbox.id`；payload 只放
kind/attempts/`seq`/`event_id`/`payload_sha256`/`error_sha256`，**不放事件原文**）、
`outbox_delivered`（补发成功）、`outbox_failed`（attempts 达上限、放弃）。
**P3-b 新增** `model_metrics_sync`（`actor="model_metrics_source"`、
`object_type="model_metrics"`、`object_id=feed 文件名`；只在 `emitted>0` 时写一条，
payload 只有 runs/emitted/skipped/feed/pairs 摘要）。
**P6-1 新增** `human_reply`（`actor=sender`、`object_type="human_chat"`、
`object_id=human-chat 行 id`；payload 只有 `reply_to / inbox_line_id / text_sha256 /
kind / seq / conversation / thread / file`，**不落回答原文**）。

---

## 7. inbox（对外事件）契约

文件名（与 DSH Source 约定一致，Source 代码见
`dsh-quant-company/src/sources/{risk-monitor,account-paper,model-monitor,human-chat}.ts`）：

| kind | 文件 | Source |
|---|---|---|
| `risk` | `risk-monitor.jsonl` | S6 风控 |
| `account` | `account-paper.jsonl` | S7 纸面账户 |
| `model` | `model-monitor.jsonl` | S5 模型监控 |
| `human-chat` | `human-chat.jsonl` | 人类对话（**P6-1 起本包只写人工回答**，见 §5.10） |

> `human-chat` 不经过 `CompanyInbox.emit`：它的行是"一条消息"（`sender` / `text` /
> `addressed` / `reply_to`），不是"一个事件"，由 `human_replies.py` 单独校验与写入。
> 前三种的行仍由 `CompanyInbox` 生成（同一把目录级锁、同一套 `seq` 计数器）。

**行格式是扁平的**：Source 用 `z.looseObject` 解析，业务字段必须写在顶层，
额外字段允许。每行至少：

| 字段 | 类型 | 说明 |
|---|---|---|
| `seq` | int ≥ 0 | 全局单调递增（跨 kind、跨进程），DSH 游标 |
| `id` | str | 全局唯一，`<kind>-<seq>`；Source 用来派生 Trigger 稳定 id |
| `at` | str | ISO-8601（本地时区、秒精度） |
| `book` | str | 资金簿（`model` 事件可为空） |

各 kind 的必需业务字段（与 Source 的 zod schema 逐字段对齐）：

**risk-monitor.jsonl**

| 字段 | 类型/取值 |
|---|---|
| `kind` | `drawdown` / `exposure` / `concentration` / `liquidity` / `turnover` / `correlation` |
| `level` | `watch` / `breach` / `critical` |
| `metric` | str（本包用内部限额键，如 `maxDrawdown`） |
| `value` | number（比例） |
| `limit` | number（限额） |
| `detail` | str（可选，本包放中文说明） |

**account-paper.jsonl**

| 字段 | 类型/取值 |
|---|---|
| `date` | `YYYY-MM-DD` |
| `event` | `fill` / `reject` / `eod` |
| `order_id` / `code` / `side` / `qty` / `price` | 成交/拒单事件的可选字段（`side` ∈ `buy`/`sell`，`qty`/`price` 为 number） |
| `reason` | 拒单原因（可选） |
| `nav` | number（可选） |

**model-monitor.jsonl**

| 字段 | 类型/取值 |
|---|---|
| `strategy` | str |
| `metric` | `ic` / `decay` / `drift` / `live_backtest_gap` |
| `value` | number |
| `threshold` | number |
| `state` | `breach` / `recovered` |
| `detail` | str（可选） |
| `feed_id` / `feed` / `feed_seq` | **P3 额外字段**：指标文件里的原始 id/路径/序号（Source 忽略，便于回溯） |

本包额外写入（Source 忽略，便于审计/调试）：`schema`、`source`、`inbox_kind`、
`thread`、`type`（如 `risk.drawdown`）、`protocol_version`，
以及金额的 `*_fen` 精确整数、`ratio`、`risk_event_id`、`dedup_key` 等。

真实样例（risk-monitor.jsonl，已用 fork 的 zod schema 验证）：

```json
{"seq":3,"id":"risk-3","at":"2026-11-03T15:05:00+08:00","book":"alpha",
 "kind":"drawdown","level":"breach","metric":"maxDrawdown",
 "value":0.020101,"limit":0.02,"detail":"回撤 2.01% / 限额 2.00% = 1.01× → breach",
 "schema":"company-inbox-v1","source":"stock-classroom/company","inbox_kind":"risk",
 "type":"risk.drawdown","thread":"risk:alpha:drawdown","protocol_version":"wb-proto-v0",
 "ratio":1.00505,"risk_event_id":1,"dedup_key":"alpha:maxDrawdown:breach"}
```

- `seq`：**全局单调递增**，由 `counters.inbox_seq` 在 `BEGIN IMMEDIATE`
  事务内自增；进程崩溃可能留下**空洞**，但**绝不重复**。每个 Source 的游标
  只关心自己文件里的 seq 单调性，全局 seq 天然满足。
- `id`：`<kind>-<seq>`，全局唯一；Source 以 `key(source, id)` 派生 Trigger id，
  重复读文件不会重复开工单。
- `thread`：与 Source 完全一致的建议 Thread：`risk:<book>:<kind>` /
  `account:<book>:<date>` / `model:<strategy>:<metric>`。
- 追加：先提交 `seq` + `event_emitted` 审计，再用 `O_APPEND` 单次 write + fsync
  写文件；目录级 `_inbox.lock` 文件锁串行化多进程写入。
  Source 只读 `*.jsonl`，忽略 `_inbox.lock`；读到半行按坏行跳过即可（下轮会完整）。
- **写失败不丢（P1）**：追加失败（磁盘/权限/IO）时，先把**同一个信封**（seq/id/at/type
  全在）放进 `outbox`（pending），再把 `InboxWriteError` 抛给调用方；调度器
  `run_due` 每轮开头或 `--flush-outbox` 会按原 seq/id 补写。因此：
  **不要**在 catch 到 `InboxWriteError` 后手工重发同一业务事件（会分配新 seq，
  Source 会看到两条）。详见 §5.8。
- `paper.execute_intent` 成功后发 `event=fill`；`paper.end_of_day` 发
  `event=eod`；`RiskEngine.evaluate_and_emit` 发 `risk.*`；
  `CompanyInbox.emit_model_event` 是模型监控出口，**P3 起由
  `model_monitor.check` 消费 `model_metrics.jsonl` 自动调用**（§5.9；本包只转发指标，
  不计算 IC/漂移）。

> 内部限额键 → Source 风险类型：`maxDrawdown→drawdown`、`maxExposure→exposure`、
> `maxSingleWeight→concentration`、`maxDailyTurnover→turnover`
> （`inbox.RISK_KIND_MAP`；`liquidity`/`correlation` 预留，尚未产生）。


---

## 8. 风控口径

| kind | 计算 | 默认限额 |
|---|---|---|
| `maxDrawdown` | `(high_water_mark - nav) / high_water_mark` | 0.20 |
| `maxExposure` | `Σ持仓市值 / nav` | 0.90 |
| `maxSingleWeight` | `max(单票市值) / nav` | 0.30 |
| `maxDailyTurnover` | `当日成交名义额(买+卖) / nav`，按 `fill.trade_date` | 2.00 |

`ratio = value / limit`：

- `< 0.9` 不报；`0.9 ≤ ratio < 1` → `watch`；`1 ≤ ratio < 1.2` → `breach`；
  `ratio ≥ 1.2` → `critical`。
- **去重**：同一 `(book, kind, level)` 在 `dedup_seconds=3600` 内只落库/上报一次；
  窗口存 `risk_state`，进程重启仍有效。升级（watch→breach）是不同 level，立即再报。
- `RiskEngine.report(book)` 返回当前读数与等级（不落库、不去重），适合 MCP 只读工具。

---

## 9. 接口签名

### 9.1 Python

```python
db = CompanyDB(path=None, inbox_dir=None, timeout=30.0)
paper = PaperAccount(db, inbox=None, slippage_bps=None, emit_events=True)
risk = RiskEngine(db, paper=None, inbox=None, dedup_seconds=3600, clock=None)
evidence = EvidenceStore(db)
audit = AuditLog(db)
inbox = CompanyInbox(db, inbox_dir=None)

paper.open_account(book, capital, *, state="paper", name="", actor="system", strategy_ids=()) -> Account
paper.submit_intent(book, code, side, qty, price, idempotency_key, actor, note="") -> OrderIntent
paper.execute_intent(intent_id, fill_price, actor="system", at=None) -> Fill
paper.snapshot(book) -> BookState            # 支持 snapshot["cash"]/["nav"] 访问
paper.end_of_day(book, date, prices, *, actor="system", at=None) -> EODReport
paper.estimate_fees(side, qty, price) -> dict
paper.get_intent(intent_id) / list_intents(book=None, *, status=None, limit=50)
paper.get_fill_for_intent(intent_id) / list_fills(book=None, *, trade_date=None, limit=50)
paper.positions(book, *, include_closed=False) / get_account(book) / require_account(book)

risk.set_book_limits(book, limits, *, actor="system") -> dict[str, Decimal]
risk.limits_of(book) -> dict[str, Decimal]
risk.metrics(book, *, as_of=None) -> dict[str, Decimal]
risk.report(book, *, as_of=None) -> dict
risk.evaluate(book, *, as_of=None, persist=True, actor="system") -> list[RiskEvent]
risk.evaluate_and_emit(book, *, as_of=None, actor="system") -> list[tuple[RiskEvent, int | None]]
risk.recent_events(book=None, *, limit=50) -> list[RiskEvent]

evidence.record(entry: Mapping) -> EvidenceEntry
evidence.retract(hypothesis, reason, actor="system") -> EvidenceEntry
evidence.get(hypothesis) -> EvidenceEntry | None
evidence.history(hypothesis) -> list[EvidenceEntry]
evidence.list(*, state=None, strategy=None, hypothesis=None, latest_only=False, limit=100)

audit.append(actor, action, object_type, object_id, payload=None) -> AuditEntry
audit.list(limit=100, *, actor=None, action=None, object_type=None, offset=0) -> list[AuditEntry]
audit.verify_chain() -> (bool, str | None)

inbox.emit(book, kind, event, *, event_type=None, thread=None, actor="system", at=None) -> int  # seq
inbox.emit_detailed(...) -> InboxEvent
inbox.emit_risk_events(book, events, *, actor="system", at=None) -> list[int]
inbox.emit_account_event(book, event_type, payload, *, actor="system", at=None) -> int
inbox.emit_model_event(book, event_type, payload, *, actor="system", at=None) -> int
inbox.read(kind) / read_all() / count(kind) / path_for(kind)
```

### 9.1b Q4：live / committee / shadow

```python
# ── live 订单意向（db.LiveIntentBook）──
live = LiveIntentBook(db, committee=None)          # committee 缺省时内部新建

live.submit(book, code, side, qty, price, reason, evidence_refs=(), actor=None,
            idempotency_key=None) -> LiveIntent
live.approve(intent_id, actor=None, note="", confirmed=False, *, actor_kind) -> LiveIntent
live.reject(intent_id, actor=None, note="", confirmed=False, *, actor_kind) -> LiveIntent
live.record_execution(intent_id, actor=None, actor_kind=None, order_ref=None,
                      confirmed=False) -> LiveIntent
live.expire(intent_id, actor="system", note="", confirmed=False, *,
            actor_kind="system") -> LiveIntent     # 额外：pending 过期（不执行）
live.get(intent_id) -> LiveIntent | None
live.require(intent_id) -> LiveIntent              # 不存在 → live_intent_not_found
live.list(status=None, book=None, limit=50) -> list[LiveIntent]
live.counts() -> {pending, approved, rejected, expired, recorded_executed,
                  total, unauthorized}
live.unauthorized_executions() -> int              # 必须恒为 0

# ── 投委会（committee.Committee）──
committee = Committee(db)

committee.open_decision(topic, book="", members=(), rule="majority",
                        actor="system") -> CommitteeDecision
committee.vote(decision_id, member_id, role="", model="", vote=None,
               rationale="") -> CommitteeVote
committee.finalize(decision_id, actor=None, actor_kind=None) -> CommitteeDecision
committee.get(decision_id) / require(decision_id)
committee.votes(decision_id) -> list[CommitteeVote]
committee.list(*, status=None, book=None, limit=50) -> list[CommitteeDecision]
committee.summary(decision_id) -> dict            # 驾驶舱：tally / dissent / absent / next

# ── 影子实盘（shadow）──
prices = RealPrices(path=None, *, timeout=10.0)    # 默认 data/kline.db（SC_KLINE_DB 可覆盖）
prices.close_prices(codes, trade_date) -> dict[str, Decimal]   # 缺价的不在返回里
prices.table_name(trade_date) -> "kline_2026"
prices.close() / with RealPrices(...) as prices

run_shadow_day(db, book, trade_date, weights=None, codes=(), *, actor="shadow",
               prices=None, paper=None) -> ShadowRun
run_shadow_range(db, book, dates, weights_fn=None, *, stop_on_error=False,
                 actor="shadow", prices=None, paper=None) -> ShadowRange
# ShadowRange: list(result) → [(date, nav), ...]；.runs/.nav_series/.failed_dates
#              /.ok_count/.failed_count/.get(date)

runner = ShadowRunner(db, prices=None, paper=None, actor="shadow")
runner.run_day(book, trade_date, weights=None, codes=(), *, actor=None) -> ShadowRun
runner.run_range(book, dates, weights_fn=None, *, stop_on_error=False, actor=None) -> ShadowRange
runner.get_run(book, trade_date) / runner.list_runs(book=None, *, status=None, limit=50)
runner.nav_series(book, dates=None) -> list[tuple[str, Decimal]]
runner.summary(book, *, limit=30) -> dict          # 驾驶舱摘要
```

### 9.1c P0-1：交易日历 / 调度器

```python
# ── 交易日历（交易所日历优先；缺日历回退只读行情库，结果缓存）──
cal = TradingCalendar(price_source=None, *, calendar_path=None,
                      fallback_to_prices=True,
                      probe_codes=("000001","600000","000002"),
                      max_scan_days=15, today=None)   # today: date/str/callable，测试注入
cal.is_trading_day(date) -> bool                      # 日历命中 且 非未来；未来恒 False
cal.previous_trading_day(date) / cal.next_trading_day(date) -> date | None
#   有日历：bisect 查表（可看未来已排定交易日，最多跨 400 天）；无日历：±15 天扫行情
cal.is_last_trading_day_of_month(date) -> bool        # 有日历=本月最后一个交易日（精确）
cal.trading_days(start, end) -> list[date]            # 有日历直接过滤区间（含未来已排定）
cal.close_prices(codes, trade_date) -> dict[str, Decimal]   # 复用同一只读连接（EOD 用）
cal.source -> "calendar" | "prices" | "unavailable"   # 实际判定来源（读取会触发懒加载）
cal.calendar_loaded / cal.calendar_path / cal.calendar_range / cal.calendar_error
cal.price_source / cal.price_source_error / cal.clear_cache() / cal.close()
# 显式注入 price_source 且不传 calendar_path → 旧行情语义（source="prices"，不读日历）
# 今天（today）的 False 不缓存：行情落库后同一进程内立刻重算（行情模式）

# ── cadence ──
cad = CadenceProvider(runtime_base=None, fetcher=None, cache_seconds=300,
                      *, is_done=None, empty_falls_back=True)
cad.entries() -> dict[phase, tuple[HH:MM, ...]]        # 仅 enabled；读失败 → UX 默认表
cad.due_phases(now=None, *, trade_date=None, is_done=None) -> list[(phase, at)]
cad.source / cad.last_error / cad.refresh()

# ── 调度器 ──
sched = Scheduler(company_db_path=None, *, calendar=None, cadence=None, now=None,
                  ttl_hours=None, db=None, report_dir=None)   # db/report_dir 供测试与嵌入
sched.run_phase(phase, now=None, force=False, *, trade_date=None) -> ScheduleResult
sched.run_due(now=None, force=False, *, trade_date=None) -> list[ScheduleResult]
sched.print_due(now=None, *, trade_date=None) -> dict      # 打印门控/状态并返回摘要
sched.run_forever(interval=None, stop_event=None, dry_run=False, on_result=None) -> int
sched.close()

# ── 线程入口（Flask）──
thread = start_background(scheduler=None, *, interval=None, dry_run=False,
                          name="company-scheduler") -> Thread | None   # 已在跑 → None
stop_background(timeout=5.0) -> bool
scheduler_thread_alive() -> bool
```

`ScheduleResult`：`phase / trade_date / status(ok|partial|failed|skipped) / detail /
run_key / attempt / started_at / finished_at / executed / steps[StepOutcome] / report_path`
（`status` 是**本次调用**的状态，库里的行保留最近一次真实执行结果）。
`StepOutcome`：`action / book / status(ok|skipped|failed|ignored) / detail`。

### 9.1d P1：告警 / 发件 outbox（P3 增补重放）

```python
# ── 告警（复用 backend.notify；kind="company"；best-effort，永不抛异常）──
alerts.LEVELS = ("info", "warn", "error")
alerts.emit(level, code, title, detail="", *, key="", throttle_seconds=None,
            extra=None) -> dict
#   成功 {"ok": True, "code","level","key","throttled","item"}
#   失败 {"ok": False, "code","level","key","error"}（notify 抛任何异常都被吞）
alerts.level_for_status(status) -> str        # failed→error / partial→warn / 其它→info
alerts.list_alerts(limit=50, unread_only=False) -> list[dict]   # 只含 kind=="company"
alerts.unread_count() -> int                                    # 只数 company 未读
# 稳定告警码：SCHEDULE_FAILED / SCHEDULE_PARTIAL / OUTBOX_FAILED /
#             RISK_EMIT_FAILED / LIVE_INTENT_EXPIRED / WATCHDOG_EVENT /
#             MODEL_METRIC_BREACH / MODEL_METRIC_RECOVERED

# ── 发件 outbox（写失败重试；语义见 §5.8）──
outbox.enqueue(db, kind, event, error="", *, now=None) -> int   # 返回 outbox.id
outbox.flush(db, inbox, *, now=None, limit=50) -> dict
#   {"sent": n, "failed": n, "pending": m, "skipped": k, "errors": [...]}
outbox.pending_count(db) -> int
outbox.failed_count(db) -> int
outbox.list_failed(db) -> list[dict]          # P3：{id, kind, attempts, last_error, event_id, seq, ...}
outbox.replay_failed(db, inbox=None, *, ids=None, now=None) -> dict
#   P3：failed → pending（attempts=0）→ 立即 flush；
#   {"replayed": n, "sent": s, "pending": p, "failed": f, "errors": [...]}
outbox.OUTBOX_KINDS / outbox.OUTBOX_STATUSES / outbox.MAX_ATTEMPTS(=10)
# 调度器侧：sched.flush_outbox(now=None, *, limit=50) -> dict
#           sched.check_models(now=None) -> dict（P3；永不抛，失败带 "error"）
#           sched.sync_models(now=None, *, workbench_db=None) -> dict
#             （P3-b；永不抛，失败带 "error"；返回值同 model_metrics_source.sync）
# 包级导出（懒加载）：ALERT_KIND / ALERT_CODES / 八个告警码 /
#                    OUTBOX_KINDS / OUTBOX_STATUSES / MAX_ATTEMPTS / BASE_BACKOFF_SECONDS

# ── P3 模型指标 feed（语义见 §5.9）──
model_monitor.default_path(db=None) -> Path          # env → <db parent>/model_metrics.jsonl
model_monitor.source_key(path) -> str                # 'model_metrics:<绝对路径>'（游标主键）
model_monitor.read_feed(path=None, offset=0, *, db=None) -> (entries, new_offset)
model_monitor.check(db, inbox=None, *, path=None, now=None) -> dict
#   {"read": n, "emitted": m, "skipped": k, "offset": byte, "path": str}
#   文件不存在：{"read":0,"emitted":0,"skipped":0,"offset":0,"missing":True}

# ── P3-b 工作台指标同步（语义见 §5.9.1）──
model_metrics_source.workbench_path() -> Path        # SC_WORKBENCH_DB → <repo>/data/workbench.db
model_metrics_source.sync_feed_path(db=None) -> Path  # 与 model_monitor.default_path 同源
model_metrics_source.state_path(db=None) -> Path      # SC_MODEL_METRICS_STATE → <db parent>/...
model_metrics_source.sync(db, *, workbench_db=None, feed_path=None,
                          metric_map=None, thresholds=None,
                          max_runs=50, now=None) -> dict
#   {"runs": n, "emitted": m, "skipped": k, "missing": bool,
#    "feed": path, "state": path}
#   workbench 缺失：{"runs":0,"emitted":0,"skipped":0,"missing":True}（不抛）
#   DEFAULT_METRIC_MAP / DEFAULT_THRESHOLDS / DIRECTION（包级懒加载同名常量）
```

- `alerts.emit` 的 `throttle_seconds=None` → 用通知中心默认 300s；显式 `0` → 不节流；
  `key` 缺省 = `code`（同类告警 5 分钟内只记一条）。
- `outbox.flush` 幂等：`sent` 永不重发；`attempts` 只统计失败次数（补发成功不增加）；
  单次最多处理 `limit` 条，按 `next_attempt_at, id` 升序。
- 补发**只追加 JSONL**：不分配新 `seq`、不重复 `event_emitted` 审计、不动 `counters`。


错误统一是 `CompanyError` 子类，带 `.code` 与 `.as_dict()`；MCP 工具建议返回
`{"ok": false, "code": ..., "message": ...}`，**不要**用中文 message 做分支。

### 9.1e P6-1：人工回答写回（`human-chat`）

```python
# ── 写回（语义见 §5.10；业务规则全在 human_replies.py）──
reply = human_replies.append_human_reply(
    db, reply_to="reply-abc", text="减到 60%，明天开盘执行",
    sender="desktop", sender_name="公司驾驶舱", kind="attention",   # kind=None 关闭闸门
    inbox_dir=None, replies_path=None, human_chat_path=None, at=None,
) -> dict
#   {"item": HumanReply.to_dict(), "already": False, "seq": int, "id": str,
#    "audit_id": int, "path": str}
#   异常：ValidationError(detail.reason = unknown_reply | not_attention |
#                        text_empty | text_too_long | text_type | missing_conversation)
#         AlreadyAnsweredError（code="already_answered"；detail.item = 已有行）
#         InboxWriteError（code="inbox_write_failed"；写盘/锁/目录失败，可重试）

human_replies.list_human_replies(inbox_dir=None, limit=50, *, path=None) -> list[dict]
#   倒序（最新在前）、坏行跳过、缺文件 []、只读末尾 512KB
human_replies.find_reply(reply_to, *, path=None, inbox_dir=None,
                         tail_bytes=512 * 1024) -> dict | None      # 尾窗找原回复
human_replies.find_human_reply(reply_to, *, path=None, inbox_dir=None) -> dict | None
#   幂等检查（全文件扫描）
human_replies.resolve_inbox_dir(inbox_dir=None) -> Path
human_replies.resolve_human_chat_path(inbox_dir=None, *, default_dir=None) -> Path
human_replies.resolve_replies_path(inbox_dir=None, *, default_dir=None) -> Path
human_replies.HUMAN_CHAT_KIND = "human-chat"
human_replies.HUMAN_CHAT_FILE = "human-chat.jsonl"
human_replies.TAIL_BYTES = 512 * 1024
human_replies.HumanReply(id, at, conversation, thread, text, sender, sender_name, reply_to)
human_replies.AlreadyAnsweredError.code == "already_answered"
# 包级懒加载：append_human_reply / list_human_replies / find_reply /
#              find_human_reply / HumanReply / AlreadyAnsweredError /
#              HUMAN_CHAT_KIND / HUMAN_CHAT_FILE / resolve_human_chat_path
```

### 9.2 推荐 MCP 工具（供 Lead 接线）

只读：

| 工具 | 实现 |
|---|---|
| `sc_book_state(book)` | `CompanyDB.list_books()` + `paper.snapshot(book).to_dict()` |
| `sc_risk_report(book, as_of=None)` | `risk.report(book, as_of=as_of)` |
| `sc_risk_events(book=None, limit=20)` | `risk.recent_events(...) → [e.to_dict()]` |
| `sc_evidence_list(...)` | `evidence.list(...) → [e.to_dict()]` |
| `sc_evidence_get(hypothesis)` | `evidence.get(...)` |
| `sc_audit_list(limit=50, action=None)` | `audit.list(...)` + `audit.verify_chain()` |

写（Q3 只开纸面；**必须审批 + 幂等 + 审计**，审批在 DSH/Channel 层，不在本包）：

| 工具 | 实现 | 幂等键 |
|---|---|---|
| `sc_paper_order_intent(book, code, side, qty, price, idempotency_key, actor, note="")` | `paper.submit_intent(...)` | `idempotency_key` |
| `sc_paper_intent_fill(intent_id, fill_price, actor, at=None)` | `paper.execute_intent(...)` | `fill.intent_id UNIQUE` |
| `sc_paper_eod(book, date, prices)` | `paper.end_of_day(...)` | `(book, trade_date)` |
| `sc_evidence_record(...)` | `evidence.record({...})` | 同内容幂等 |
| `sc_evidence_retract(hypothesis, reason, actor)` | `evidence.retract(...)` | 重复撤回幂等 |
| `sc_risk_set_limits(book, limits, actor)` | `risk.set_book_limits(...)` | 覆盖式合并 + 审计 |

接线注意：

1. `SC_COMPANY_DB` / `SC_COMPANY_INBOX` 必须与 DSH Source 的 inbox 路径一致；
2. Source 按 `seq` 游标推进；`id` 用于 Trigger 稳定 id，`thread` 用于 Thread 映射；
3. 写工具必须只在 Q3 白名单里开启，且每次调用带 `actor` 与幂等键；
4. 风控由调度器调用 `evaluate_and_emit`（例如收盘后 5 分钟），而不是让 agent 自己轮询；
5. `sc_live_order_intent` **只创建 pending 意向**；批准/记录执行必须是人类的
   DSH/Channel 动作（`actor_kind='human'` + `confirmed=True`），不能挂在自动规则上。

**Q4 推荐 MCP 工具**

| 工具 | 实现 | 性质 |
|---|---|---|
| `sc_live_intent_submit(book, code, side, qty, price, reason, evidence_refs, actor, idempotency_key)` | `live.submit(...)` | 写（只创建 pending） |
| `sc_live_intent_list(book=None, status=None, limit=20)` | `live.list(...) → [i.to_dict()]` | 只读 |
| `sc_live_intent_counters()` | `live.counts()` | 只读（含 `unauthorized`，必须 0） |
| `sc_live_intent_approve(intent_id, actor, note, confirmed)` | `live.approve(..., actor_kind="human")` | 写（**人审闸门**，MCP 侧只能由人类会话触发） |
| `sc_live_intent_reject(intent_id, actor, note, confirmed)` | `live.reject(..., actor_kind="human")` | 写（人审） |
| `sc_live_execution_record(intent_id, actor, order_ref, confirmed)` | `live.record_execution(..., "human", ...)` | 写（登记券商侧已执行，不下单） |
| `sc_committee_open(topic, book, members, rule, actor)` | `committee.open_decision(...)` | 写 |
| `sc_committee_vote(decision_id, member_id, role, model, vote, rationale)` | `committee.vote(...)` | 写（agent 可投） |
| `sc_committee_finalize(decision_id, actor)` | `committee.finalize(..., actor_kind="human")` | 写（chair 规则必须人类） |
| `sc_committee_summary(decision_id)` | `committee.summary(...)` | 只读（驾驶舱） |
| `sc_shadow_run_day(book, date, weights=None)` | `run_shadow_day(db, ...)`（用默认 RealPrices） | 写（纸面） |
| `sc_shadow_summary(book, limit=30)` | `ShadowRunner(db).summary(book)` | 只读 |

> `sc_live_intent_approve/reject` 与 `sc_committee_finalize` 在 MCP 侧应只暴露给
> 人类会话（`actor_kind='human'` 由工具实现写死，不接受调用方传入），
> **绝不能**放进 auto 规则或 agent 的自助工具面。

---

## 10. 已知限制与简化（诚实清单）

1. **没有实盘**：不接券商、不下单、不做 live intent；`shadow` 只是纸面簿状态。
2. **只实现四种限额**（回撤/暴露/集中度/换手）；计划里提到的流动性、相关性、
   行业集中度未实现。
3. **滑点量化偏差**：协议 v0 滑点不取整，本账本按分量化（单笔 ≤ 0.005 元）；
   佣金/过户费/印花税逐分一致。
4. **无公司行为**：不处理分红、送转、拆并股、配股；持仓成本不因除权调整。
5. **无 T+1 / 涨跌停 / 停牌 / 一字板校验**：这是“账本”，不是撮合引擎；
   这些规则属于工作台回测引擎（`backend/workbench`）。
6. **不允许卖空**：卖出数量不得超过持仓（`insufficient_position`）。
7. **EOD 事件是 at-least-once 语义的补救**：先提交账本再写文件；写文件失败时
   账本仍有效、返回 `emitted=False`，同价重跑会补发（`event_seq IS NULL` 时不再
   走幂等短路）。若一天内用不同价格重复 EOD，会产生新 seq（同一 thread），
   Source 侧应按 thread 归并；不要把 EOD 当实时报价刷新器。
8. **inbox seq 允许空洞**：崩溃/写失败可能跳号，但不重复；Source 不得假设连续。
   风控事件是“先落库去重、再发件”：若发件失败，同一 `(book,kind,level)` 在 1 小时
   窗口内不会重发（`risk_event` 历史仍在，可巡检/人工重放）。这是“宁可漏报一次、
   不重复打扰”的有意取舍，调度器应对发件失败告警。
9. **证据库**：单 hypothesis 单行版本链；`run_id`/`manifest_hash` 只做非空校验，
   不校验哈希格式；manifest 文件本身不入库（留给工作台产物）。
10. **审计摘要不保密**：只保证完整性；弱 payload 可能被字典攻击，禁止放凭据。
11. **单库单写者假设**：多进程写是安全的（SQLite 锁），但没有连接池/重试队列；
    高并发应在外层串行化或换服务化存储。
12. **DB 无加密**：依赖仓库 `.gitignore`（`*.db`）与磁盘权限；备份策略由部署层负责。
13. **只在 Windows + Python 3.14 实测**；POSIX 文件锁分支保留但未在本机跑过测试。
14. **模型监控只提供事件出口**：IC 衰减/漂移计算不在此包（属于模型监控 Source）。

### 10.1 Q4 已知限制与简化（诚实清单）

1. **live 意向仍不是订单**：没有券商客户端、没有下单/改单/撤单、没有成交回报对账；
   `record_execution` 只是人填的“我已在券商侧执行”的登记（`approved_order_ref`
   是自由文本，不校验格式，也不回连券商核对）。
2. **谁算“人类”靠调用方声明**：本包没有鉴权，`actor_kind='human'` 是 API 参数；
   安全边界是“代码/触发器不可能让 system 自动批准”，不是身份认证。
   真正的人审闸门在 DSH/Channel 层（工具只暴露给人类会话）。
3. **`decided_by_kind` 是本包加的列**（任务给的列清单之外）：没有它，DB 层无法区分
   “人类批准”与“系统写的批准”；`live_intent` 的金额列同理用 `price_fen`（整数分），
   `shadow_run` 用 `nav_fen`，遵循包内“金额不得用 REAL”的红线。
4. **`expire` 是额外方法**（状态枚举里有 `expired`）：只允许 pending → expired，
   system 也可调用；没有自动过期扫描器（留给调度器按 TTL 调用）。
5. **committee**：`no_quorum` 是终态（要重开新决策，不能重新开票）；
   `chair` 规则下“人类主席签署 + 票数不反对”即可 approve（主席可以 tie-break），
   不实现“主席可否决多数”的强否决语义；`members` 最多 32 人；无通知/催票。
6. **shadow**：
   - 不做涨跌停/停牌/T+1/一字板/公司行为校验——撮合语义在工作台引擎；
   - 不做行情质量过滤（指数污染兜底在 `backend/strategy`；本包只用 6 位裸码查表）；
   - `weights` 是完整目标组合（不在其中的持仓清零）；买单按可用现金逐手下调，
     买不起的 code 记在 `ShadowRun.skipped`（不落库）；
   - 失败日只写 `status='failed'` 行，不写净值/成交（事务回滚），
     且**不会覆盖**同日的成功记录；
   - 行情源：WAL 为空时用 `mode=ro&immutable=1`（不建 sidecar，但会忽略未 checkpoint
     的 WAL —— 本仓 `kline.db-wal` 实测为 0 字节）；WAL 非空时要求 `-shm` 已存在，
     否则拒绝打开（避免在 `data/` 造 sidecar）；
   - `run_shadow_day` 取价在事务外、记账在事务内；若取价期间持仓发生变化，
     新持仓 code 会按 `missing_price`（detail.reason=`position_changed`）失败整日。
7. **事件面**：Q4 只复用 `account-paper` 的 fill/eod 事件；live/committee/shadow
   没有新增 DSH Source 事件（如需工单，由 Lead 在接线层映射，不在此包编造事件）。

### 10.2 P0-1 已知限制与简化（诚实清单）

1. **日历覆盖范围有限**：默认文件只覆盖 **1990-12-19 ~ 2026-12-31**（8797 个交易日），
   范围外日期（且 `<= today`）按非交易日处理并只 warning 一次（不 crash）。文件不会自动
   生成/下载，需数据管线或 Lead 每年更新；2027 年起若忘记更新，调度器会把所有日期当非
   交易日（只 warning 一次），表现为“整月不跑”，排查先看 `calendar_error` /
   `calendar_range` / `source`。
2. **回退是降级，不是等价**：文件缺失/坏 JSON/空数组 → warning + 旧“工作日且当天
   `kline.db` 有行情”判定；此时“节假日”和“行情还没落库”仍不可区分（`pre_open` 会等到
   数据落库后才跑）。`fallback_to_prices=False` 时 fail-closed（所有日期非交易日）。
   日历模式只回答“是否开市”；`close` 的 EOD 仍要当天收盘价，行情管线晚于 `at` 时该簿
   会 `partial`/缺价（不会用旧价假装当日），且当天不自动重试（见第 4 条）。显式注入
   `price_source` 且不传 `calendar_path` 的旧调用**仍走行情模式**（兼容既有测试与自定义
   行情源）。
3. **月末判定**：有日历时精确（本月最后一个日历交易日；日历未覆盖到月末时无法证明 →
   `False`）；回退行情模式仍是旧保守口径（未来工作日无法证明不是交易日 → 可能漏判，
   需 `--once --phase monthly --date <最后交易日> --force` 手工补）。没有做“次月自动补
   上月”的 catch-up（避免意外历史改写，留给产品决策）。
4. **`partial` 也算“已执行”**：某簿缺价被跳过 → 整体 `partial` → 当天不再自动重试
   （符合幂等契约）；要补跑请 `--force`。
5. **`open` 没有内置业务**：默认表不排 open；即使在运行时配置了 open 条目，也只做
   `risk_assess`（没有开盘调仓/追加下单——本包没有下单能力）。
6. **风控读数的时间口径**：`risk_assess` 用真实 `now` 做 1 小时去重窗口与换手日统计；
   `--date` 补跑历史日期时，换手仍按“真实今天”的成交统计（历史补跑的风控读数仅供参考）。
7. **报表是事实快照，不是研报**：周/月报只写 JSON（books/risk/evidence/live/audit），
   不生成 PDF/图表，也不做归因；周报按交易日命名、月报按月份命名，**同月重跑覆盖**，
   没有历史版本。
8. **单写者假设**：同进程只应有一个 `Scheduler`（`start_background` 已在进程内去重）；
   跨进程靠 `run_key` 幂等 + SQLite 锁串行化，但两个 owner 同时跑会产生重复尝试与
   重复审计（`schedule_run` 行仍只有一行）。
9. **模型指标不在这里计算**（P3 之后）：`model-monitor.jsonl` 的事件由
   `model_monitor.check` 消费外部指标文件产生，**IC/衰减/漂移的计算仍不在本包**
   （研究流水线/工作台负责）。没有指标文件时 close 只记 `model_check: read=0 ... missing=true`。
10. **dry-run 不建业务数据但仍会初始化库**：`--dry-run` 不写 `schedule_run`、不跑 EOD、
    不写报表，但打开公司库会执行幂等建表/迁移（与其它入口一致）。
11. **时区**：全部按本机本地时区（与公司包其余部分一致），没有 TZ 参数；跨时区部署
    需要外层保证本地时间正确。

### 10.3 P1 已知限制与简化（诚实清单）

1. **at-least-once，不是 exactly-once**：先写 JSONL 再标 `sent`；两步之间崩溃会重发
   同一条（`seq` 相同）。Source 按 `seq` 游标推进时要容忍"同一 seq 读两次"，
   按 `id` 去重最稳。这是有意的取舍——宁可重复，不可丢。
2. **outbox 与公司库同盘**：inbox 目录写不进去时 outbox 通常仍可用（DB 在另一路径），
   但**如果公司库本身所在磁盘坏了**，outbox 也写不进去（`_enqueue_failed` 只记日志、
   原异常照抛）→ 仍会丢这一条。没有跨盘/跨机备份。
3. **失败终态只支持人工重放**：`status='failed'` 之后不再自动重试；
   P3 起有 `--outbox-list` / `--outbox-replay [--id N ...]`（`outbox.list_failed` /
   `replay_failed`），但**没有守护进程自动重放**，也没做批量分页/告警升级；
   重放后如果磁盘仍坏，行会以 `attempts=1` 回到 pending 继续退避。
4. **只覆盖三类 inbox 事件**：告警（`notifications.json`）、周/月报、审计都不走 outbox
   ——它们本来就落 DB / 由各自机制处理，不依赖 JSONL 送达。
5. **告警节流是进程内内存**（`notify._last`）：进程重启后节流清零；多进程各自节流，
   同一故障可能被记多次。**没有** 告警确认/静默/升级（escalation）机制。
6. **通知中心只保留最近 500 条**（`notify.MAX_KEEP`）：`list_alerts` / `unread_count`
   只能统计这 500 条窗口内的 company 项；更早的告警会被滚动丢弃。
7. **级别只有三档**（info/warn/error），映射固定（failed→error、partial→warn、
   其它→info）；没有自定义严重度或告警路由。
8. **`WATCHDOG_EVENT` 只定义码**：watchdog 事件的生产者在
   `backend/agent_runtime/watchdog.py`（另一条线），本包不产生、不消费。
9. **性能/批量**：`flush` 逐条一个 `BEGIN IMMEDIATE` 事务 + 一次文件 fsync，
   单次最多 50 条；几万条积压时会慢（但不会错），需要多次调用或写循环脚本。
10. **schema v5 单向**：旧版本代码（`SCHEMA_VERSION=company-db-v4`）打不开 v5 库
    （会报 `schema_version_mismatch`），没有降级迁移；回滚需备份库或重建。
11. **EOD 可能被补发两次**（§5.8 末段）：`paper.end_of_day` 的"重跑补发"与 outbox
    补发是两条独立路径；同一天可能出现两条 `account.eod`（thread 相同、seq 不同），
    由 Source 按 thread 归并。要避免就别重跑 EOD，交给 outbox。
12. **没有告警→工单闭环**：本包只把告警写进通知中心；工单/审批仍由 DSH 侧完成。

### 10.4 P3 已知限制与简化（诚实清单）

1. **只消费/只搬运，不计算**：`model_monitor` 不读行情、不算 IC/衰减/漂移；
   `model_metrics_source` 也只把工作台 `run_metric` 搬进 feed，不做任何指标计算；
   指标值/阈值完全由研究线（研究流水线/工作台）决定。本包只做 schema 校验、
   映射、转发、去重与告警。
2. **feed 是"文件 + 字节偏移"**：没有文件锁/多写者协议，生产方必须**只追加**
   （一行一条、以换行结尾）。文件被整体重写时靠 `offset > size` 自愈并重扫，
   但"同长度原地改写"无法检测（极少数情况下会漏读被改写的那几行）。
3. **半行策略是保守的**：末尾无换行的最后一段不消费（等下次），因此生产方写完最后
   一行后必须补换行，否则该行要等到下一次追加/下一个换行才被看到。
4. **去重状态是"最近一次"**：只记住每个 `(strategy, metric)` 的最近 state/value；
   不保存完整历史（历史在 `model-monitor.jsonl` 的正本里）。无法区分"刚恢复又越界"
   与"一直越界"以外的模式，也不做告警抑制/确认。
5. **游标按文件路径分**：换路径 = 新游标（会重新发一次当前状态的事件，Source 按
   `id` 去重即可）；同一路径的文件被替换会被当成截断重扫。
6. **跳过 ≠ 不丢**：坏行被跳过（计入 `skipped`）且游标**继续前进**；需要审计坏行
   请让生产方在写入前自检（本包不保留坏行原文，只打 debug 日志）。
7. **发件失败的单行**：`emit_model_event` 抛错（例如 `InboxWriteError`）时事件已进
   outbox，游标继续前进（不会丢）；若是其它异常则只记录在 `check()["errors"]` 并跳过
   该行——没有逐行重试队列（重试语义在 outbox 层）。
8. **告警不节流**：模型告警刻意传 `throttle_seconds=0`（状态机已去重）；同一策略
   大量指标同时越界会一次写多条通知（受 `notify.MAX_KEEP=500` 滚动窗口约束）。
9. **CLI 没有常驻参数**：`--check-models` 只跑一次；周期消费靠 close phase（每天一次）
   或 `--loop`。feed 更新频率高于 close 时，中间状态会被合并（只看到最新一条）。

### 10.5 P3-b 工作台指标同步（诚实清单）

1. **指标名没有固定约定**：工作台 runner 目前只写 `strategy.<绩效指标>`
   （`total_return` / `annualized` / `mdd` / `sharpe` …），**没有 IC/衰减/漂移**。
   默认表会剥掉 `strategy.` 前缀，所以研究侧写成 `strategy.ic` 就能命中；
   匹配不到时 `emitted=0` 且 `runs>0`（不是故障），可用 `metric_map=` 覆盖。
2. **segment 被简化**：只按 `overall` → `all` → `''` → 第一行的优先级取**一条**；
   没有"每个 segment 各写一行"的语义（train/test/validation 的 IC 不会分别产出）。
3. **一个 `(strategy, metric)` 只取最新 run**：旧 run 不会回填；同一 run 改值不会重发
   （feed id 固定 `wb:<run_id>:<metric>`）。要看历史/修正值请换
   `strategy_version`（新策略版本）或走外部流水线直接写 feed。
4. **feed 是"至少一次"**：先追加 feed、再原子写状态文件；两步之间崩溃/状态写失败会
   导致下次重复追加同一行。消费端状态机对"同状态同值"会去重，但 `breach` 恶化
   重复行仍可能再告警一条（不会丢事件）。
5. **只读 workbench 的边车**：`mode=ro` 下 SQLite 仍可能为 WAL 库创建 `-shm`/`-wal`
   边车（不是本包写业务数据）；目录只读时退回 `immutable=1`，此时若写者正在提交，
   可能读到旧快照（宁可旧读，不阻塞/不写库）。
6. **状态文件没有跨进程锁**：只应有一个 scheduler owner（§5.7 Flask 接线）；
   两个进程同时 sync 可能各写一次（幂等粒度是"每个 pair 一条最新"，不保证严格一次）。
7. **阈值是策略默认值**，不是按策略/样本校准的：`DEFAULT_THRESHOLDS`
   （ic 0.02 / decay 0.20 / drift 0.10 / gap 0.10）只是公司层约定；
   研究侧应在写 `run_metric` 时给出自己的口径，或用 `thresholds=` 覆盖。
8. **不校验指标合理性**：不检查覆盖率/样本量/异常值，`value` 有限数字即搬运；
   0 或极端值都会原样进 feed（由消费端阈值语义决定 breach/recovered）。
9. **策略字段不归一化**：`strategy_version` 原样使用（建议 `S-REV` 这种格式）；
   全空时退回 `"unknown"`，多个空策略会合并成同一个 `unknown|metric` 对。
10. **CLI 只跑一次**：`--sync-model-metrics` 不常驻；周期同步靠 close phase 的
    `model_sync`（每天一次）或外部定时调用。

### 10.6 P6-1 已知限制与简化（诚实清单）

1. **尾窗 512KB 是硬边界**：`reply_to` 只有在 `replies.jsonl` 末尾 512KB 内才找得到；
   更老的 `attention` 行会报 `unknown_reply`（驾驶舱视为"原回复已过期"）。要改窗口
   必须同时改 `GET /api/company/replies` 的 `REPLIES_TAIL_BYTES`，两边口径不能分叉。
2. **幂等检查读全文件**：`human-chat.jsonl` 每行 ≤ ~12KB 且人工回答量级很小，所以
   不做索引/游标；文件长到几十 MB 时每次回答都会扫一遍（可接受，但不是无限可扩展）。
3. **`sender` 是自由文本**：默认 `desktop`，API 允许 body 覆盖。本包**不校验**它是否在
   DSH 的 `policy.sources.human-chat.allowed` 名单里——名单在运行时配置里，本包没有
   读运行时设置的依赖（`sender` 是否被接受由 DSH 侧判；`addressed=true` 已让它走
   "明确请求"那条准入）。
4. **没有 outbox 兜底**：写盘失败就是 503 让人重试（人工动作可重试）；不像机器事件
   那样落 outbox 补发。写失败会消耗一个 `seq`（空洞、不重复）。
5. **写文件成功但审计失败**：接口返回 503，但行已经在 `human-chat.jsonl` 里（Source
   会消费）。此时重试拿到 409（幂等），不会写第二行；审计缺口只能人工补记。
6. **不校验 `ticket_id` 是否仍活跃**：原回复里带 `ticket_id` 就照抄；工单是否已结束/
   超时由 DSH 侧判定（本包看不到工单状态，也不改工单）。
7. **只写不改**：没有撤回/编辑接口，写错了也不能改答案（同一 `reply_to` 会被幂等挡住）。
   要改只能走新的业务动作。
8. **`GET /replies/human` 只读尾窗**：比窗口更老的回答看不到（DB 审计里仍有
   `human_reply` 记录），也不提供按 `reply_to`/`ticket_id` 的过滤参数。

---

## 11. 测试与验收

```powershell
cd "D:\小光工作区\projects\stock-classroom"

C:\Python314\python.exe -m unittest backend.company.tests.test_company -v    # 52
C:\Python314\python.exe -m unittest backend.company.tests.test_q4 -v         # 37
C:\Python314\python.exe -m unittest backend.company.tests.test_bootstrap -v  # 8
C:\Python314\python.exe -m unittest backend.company.tests.test_scheduler -v  # 43
C:\Python314\python.exe -m unittest backend.company.tests.test_calendar -v   # 34
C:\Python314\python.exe -m unittest backend.company.tests.test_p1 -v         # 44
C:\Python314\python.exe -m unittest backend.company.tests.test_p3 -v         # 43
C:\Python314\python.exe -m unittest backend.company.tests.test_model_sync -v # 36
C:\Python314\python.exe -m unittest backend.company.tests.test_p6 -v         # 28
C:\Python314\python.exe -m unittest backend.api.tests.test_p6_api -v         # 16（P6-1 HTTP 契约）
C:\Python314\python.exe -m backend.company.scheduler --print-due --db <临时库>
C:\Python314\python.exe -m backend.company.scheduler --flush-outbox --db <临时库>
C:\Python314\python.exe -m backend.company.scheduler --outbox-list --db <临时库>
C:\Python314\python.exe -m backend.company.scheduler --outbox-replay --id N --db <临时库>
C:\Python314\python.exe -m backend.company.scheduler --check-models --db <临时库>
C:\Python314\python.exe -m backend.company.scheduler --sync-model-metrics --workbench-db <临时工作台> --db <临时库>
C:\Python314\python.exe -m py_compile backend/company/*.py
```

P0-1 测试覆盖（43 个，`tests/test_scheduler.py`）：

- 日历（行情模式回归）：周末 False（即使塞进数据）、工作日无行情 False、正常交易日 True、
  未来日期 False、previous/next、月末最后交易日（含月末是周末）、`trading_days` 区间、
  历史结果缓存 / **今天 False 不缓存**、行情源坏掉 fail-closed、非法日期、`close_prices`
  复用同一源；真实 `data/kline.db` 只读抽查（懒加载的确实是 `RealPrices`，无库则 skip）；
- cadence：默认回退（UX 表、无 open）、运行时 enabled 取值 + 多 at + 非法 phase/at 忽略、
  fetch 异常只记 debug、空 cadence 默认回退（`empty_falls_back=False` 时严格为空）、
  缓存与 `refresh`、`due_phases` 时间/已完成/`trade_date` 覆盖；
- 幂等/门控：第二次 `skipped`（不写库不审计）、`failed` 重试覆盖行且 `attempt+1`、
  `--force` 覆盖、周末/节假日 close 不执行且每天只记一次、weekly 只在周五、
  monthly 只在月末交易日、`run_due` 顺序与二次全 skipped、运行时 cadence 控制到点项、
  `print_due` 的 due/gated 区分；
- expire：旧 pending → `expired` + 审计、新鲜 pending 不动、重复过期幂等、
  `SC_COMPANY_LIVE_INTENT_TTL_HOURS` 覆盖、非法 TTL 回退 24h；
- close：paper + shadow 各一簿 → EOD 手算 NAV 落库、`shadow_run ok` 且不调仓、
  风控事件写 `risk-monitor.jsonl`、`schedule_run ok` + 审计、周报文件、缺价簿
  `partial` 且其他簿继续、影子缺价写 `shadow_run failed`、EOD 失败 → `partial` → force 重跑；
- 迁移：v2 → v5（旧数据可读、`schedule_run`/`outbox`/`model_metric_cursor` 存在且
  CHECK 生效、迁移审计与哈希链、重复打开不再迁移）、v1 直达 v5、未知版本仍
  `schema_version_mismatch`；
- 线程/CLI：`start_background` 幂等 + 可停止 + 线程退出关闭 scheduler、
  `run_forever` 响应 stop_event、`main([...])` `--once --print-due`/`--dry-run`、
  `python -m backend.company.scheduler` 子进程冒烟。

日历升级测试覆盖（34 个，`tests/test_calendar.py`，2026-11）：

- 真实日历（文件存在才跑）：2026-10-01 国庆 False、周末 False、2026-11-04 交易日 True、
  2026-10-30 为 10 月最后交易日、prev/next 跨国庆（09-30 ↔ 10-08）、2026-12-31 之后
  无下一条、1990-12-19 为范围下界；
- fixture：懒加载只读一次 + `source="calendar"`、命中/未命中/周末/未来 False、跨节假日
  与周末 prev/next、最早/最晚边界 None、400 天扫描上限、月末交易日、`trading_days`
  含端点/空区间/未来已排定、非法日期仍抛 `ValidationError`；
- 回退与边界：文件缺失/坏 JSON/空数组/非数组 → warning + `source="prices"`、非法条目
  跳过、`fallback_to_prices=False` → `"unavailable"` fail-closed（不碰行情源）、
  覆盖范围外 warning 一次、`SC_TRADE_CALENDAR` 覆盖生效、显式注入 `price_source`
  的旧签名保持行情语义（不读日历、忽略 `SC_TRADE_CALENDAR`）。

P1 测试覆盖（44 个，`tests/test_p1.py`）：

- **告警**：八个码/三级别常量稳定；`emit` 调 `notify.push` 的 kind/level/detail/key/
  throttle/`extra={"code",...}` 逐参数断言；`key`/`throttle_seconds`（含 0=不节流）透传；
  notify 抛异常被吞且返回 `ok=False`；level/空 code/空 title 归一；
  `list_alerts`/`unread_count` 只保留 `kind="company"`（mock 混合 kind）；
  **真实 `backend.notify`（临时 PATH）**写入/未读/已读/`mark_read` 全链路；
- **outbox 单元**：`enqueue` 写 pending 行（next_attempt_at=now、attempts=0、last_error）
  + `outbox_enqueued` 审计 + Decimal→JSON number；非法 kind/非 Mapping 拒绝；
  `flush` 成功 → **原 seq/id 写回**、`status=sent`、`attempts` 不增加、`outbox_delivered`
  审计、inbox 恰好一行、哈希链完整；失败 → `attempts+1`、`next_attempt_at` 退避
  （30s→60s…）、pending 保留、error 摘要落库；退避未到不进 due 集合；
  `attempts>=10` → `failed` + `OUTBOX_FAILED`(error) 告警且不再重试；`sent` 不重发；
  两次 flush 只写一次；`limit` 与 `next_attempt_at,id` 取数顺序；`failed` 行不重发；
- **集成（inbox×outbox）**：monkeypatch `_append_event` 抛 OSError → risk 事件进 outbox
  + `RISK_EMIT_FAILED` 告警 + `event_emitted` 审计仍在，恢复后 flush 补发（seq/id 不变、
  恰好一行）；paper EOD 发件失败同理（账本已提交、`emitted=False`，恢复后补发 `account.eod`）；
  一个 book 发件失败不阻断另一个 book；`_append_event(InboxEvent)` 与
  `_append_event(envelope)` **逐字节相同**；pending 跨连接重开仍可补发；
  正常 emit 不产生 outbox 行；
- **调度器**：`run_due` 先 flush（即使无 phase 到点也补发）、phase detail 带
  `outbox: sent=N pending=M`、`print_due`/dry-run 不 flush、`flush_outbox()` 公共方法；
  `failed`→`SCHEDULE_FAILED`(error)、`partial`→`SCHEDULE_PARTIAL`(warn)、`ok`/weekly
  成功不告警、live 过期→`LIVE_INTENT_EXPIRED`(info)；
- **迁移**：v3 库 → v5（旧 `fill`/`schedule_run` 可读、`outbox` 存在且可用、迁移审计一条、
  哈希链、重复打开幂等、CHECK 约束生效）；
- **CLI**：`main(["--flush-outbox", "--db", ...])` 打印 `outbox: sent=N pending=M`；
  `python -m backend.company.scheduler --flush-outbox` 子进程冒烟（退出码 0 + 真实补发）。

P3 测试覆盖（43 个，`tests/test_p3.py`）：

- **feed 读取/游标**：缺文件 → `{read:0,emitted:0,skipped:0,offset:0,missing:true}` 不报错、
  空文件建 offset=0 游标、坏行（非法 JSON / 数组 / 缺字段 / 未知 metric / 非法 state /
  非数字 value）全跳过但继续消费后续行、正常事件字段/thread/`feed_id` 与 offset 前进、
  **重启后 read=0 不重复**、半行不消费（补换行后下一轮才读）、文件截断自动重扫、
  `SC_COMPANY_MODEL_METRICS` 与显式 `path=` 各自独立游标；
- **状态机**：同状态同值不重发、state 变化发、breach 恶化发、breach 改善不发、
  连续 recovered 不发、`drift` 越高越差的方向语义、多策略互不串状态；
- **告警**（mock `alerts.emit`）：首次 breach=warn、恶化=error、recovered=info、
  去重时不告警、告警抛错不影响发件；`extra` 带 strategy/metric/state/value/threshold/feed_id；
- **迁移**：v4 库（无 `model_metric_cursor`）→ v5（表/列存在、旧 `schedule_run`/`outbox`
  可读、游标立即可用、迁移审计一条 + 哈希链、重复打开幂等）；
- **调度器**：`Scheduler.check_models()` 返回读数、close phase 末尾执行 `model_check`
  且 `detail` 含 `model_check: read=N emitted=M`、feed 缺失仍 `ok`（`missing=true`）、
  check 抛错只让 phase `partial`（step `failed`，不中断 EOD/风控）；
- **outbox 重放**：`list_failed` 空/行摘要（含 event_id/seq）、全部重放 → sent + inbox
  写入 + 行重置、只重放指定 id、不存在的 id 跳过、pending 不受影响、发件仍失败 →
  留在 pending（attempts=1）、已 sent 不重复、`outbox_replayed` 审计 + 哈希链；
- **CLI**：`--outbox-list` 计数与行摘要、`--outbox-replay`（全部 / `--id` / 不存在 id）、
  `--check-models`（有 feed 与缺 feed）的 stdout 与退出码。

P3-b 测试覆盖（36 个，`tests/test_model_sync.py`）：

- **映射**：4 类指标（含 `rank_ic`/`ic_decay`/`psi`/`live_vs_backtest_gap` 别名）→
  feed 行 id/at/strategy/threshold/state/detail；名字归一化（小写/`-`→`_`/去空白）与
  别名顺序；**`strategy.` 前缀剥离**（`strategy.ic` 命中、`bench.ic` 不误命中）；
  segment 优先级（overall → all → 空串 → 第一行）；策略三级回退
  （strategy_version → params_json.strategy → kind → unknown）；ic/drift 的方向与
  等于阈值算 recovered；阈值覆盖（含非法值忽略）；`metric_map` 覆盖；
- **幂等/状态**：同 run 二次 sync `emitted=0`；新 run 只追加新行；同 run 改值不重复；
  状态文件损坏/`feed` 路径不匹配 → 空状态重同步；原子写（无 `.tmp` 残留）；
- **过滤/坏值**：非 finished（running/failed/interrupted/ok）忽略、`DONE` 大小写兼容；
  `max_runs` 截断；无映射指标的 run 跳过；非数字 value 跳过；run/run_metric 表缺失 → 0；
- **feed/审计/只读**：缺工作台 → `missing=true` 不抛；追加保留旧行、旧文件末尾缺换行
  自动补分隔符、目录不存在则创建；`emitted>0` 才写 `model_metrics_sync` 审计（哈希链
  完整）；同步后 `workbench.db` 字节不变、无 sidecar；
- **调度器/CLI**：`Scheduler.sync_models` 返回读数、工作台缺失不报 error；close 链
  `model_sync` 紧邻 `model_check` 之前且 detail 含 `model_sync: runs=N emitted=M`；
  sync 抛错 → step `failed` → `partial`，check 仍执行；`--sync-model-metrics`
  （有/缺工作台）stdout 与退出码；
- **端到端**：sync 后 `model_monitor.check()` 读到 4 条事件、游标 offset=feed 大小、
  二次 check `read=0` 不重复。

P6-1 测试覆盖（28 个 `tests/test_p6.py` + 16 个 `backend/api/tests/test_p6_api.py`）：

- **行格式**：`seq/id/at/conversation/thread/reply_to/addressed/sender/sender_name/text/
  ticket_id` 逐字段；`id=human-<seq>-<ts_ms>` 且毫秒与 `at` 一致（UTC、毫秒精度）；
  `thread`/`ticket_id` 缺失时**不写字段**；`sender_name` 空白时省略；`conversation`
  缺失按 thread 去前缀回退，conversation+thread 都缺 → `missing_conversation`；
- **seq/追加**：`seq` 与 `CompanyInbox.emit` 共享全局计数器（risk 事件 1 → 两条回答
  2/3）；第二行是**追加**不是覆盖（前缀字节不变）；目录不存在自动建；`_inbox.lock` 落盘；
- **校验**：`unknown_reply`（含 replies 文件缺失）、`not_attention`（result /
  acknowledgement / 缺 kind / 非法 kind 四种）、`kind=None` 关闭闸门、空/超长（4000
  是允许上界）/非字符串 text、空 `reply_to`、尾窗挤出旧行后 `unknown_reply`；
- **幂等/并发**：第二次回答 → `AlreadyAnsweredError`（`detail.item` 是已有行、文件只
  一行）；两线程 `Barrier` 抢同一 `reply_to` → 恰好一个成功、一个 409、文件一行；
- **写失败**：mock `_write_locked` / `_exclusive_lock` 抛 OSError → `InboxWriteError`
  （不落半行、不写审计、`seq` 留空洞），重试成功（`seq=2`）；
- **审计**：`human_reply` 的 actor/object_type/object_id、payload 摘要 = `digest_payload`
  重算值、哈希链完整、每条回答一条；
- **列表**：倒序 + limit、坏行/空行/非对象跳过、缺文件 `[]`、limit 非法；
- **HTTP**：无通道 400（`company_human_channel_required`，且不落盘不审计）、200 的
  `item/already/seq/audit_id`、自定义 sender 透传、unknown_reply / not_attention / text
  三类 400（`company_invalid_argument` + `details.reason`）、重复 409
  （`company_already_answered` + `details.item`）、写盘失败 503（可重试
  `company_human_reply_write_failed`）、body 非 object 400、GET 倒序 / limit 夹取
  （0→1、9999→200、NaN→50）/ 坏行跳过 / 缺文件 200、GET 不需要通道也不需要 DB、
  `SC_COMPANY_REPLIES` 只改"读哪里"不改 human-chat 落点。

Q4 测试覆盖（37 个，`tests/test_q4.py`）：

- live：submit 只创建 pending、非 live book 拒绝、入参校验、幂等键、
  approve 需 human + confirmed、system 一律拒绝、pending 不能记录执行、
  approved 才能记录、重复记录幂等/不同订单号拒绝、**绕过 API 直接 SQL 改 status
  被触发器拒绝**（含空壳 approved）、payload/历史不可改删、expire、list 过滤、
  `unauthorized_executions()==0`、审计链完整且不落明文；
- committee：三种 rule、quorum 不足、平票 reject、unanimous 全票/缺票、
  chair 必须人类签署、成员校验/重复投票/关闭后投票、dissent_json、
  finalize 幂等、票与结论不可改、summary；
- live×committee：引用未批准/未决/不存在的决策 → `committee_not_approved`，
  引用已批准 → 通过；
- shadow：tiny kline fixture（TEXT 日期 + REAL 收盘）→ 单日 NAV 手算、
  缺价 `missing_price` 且不落账、非 shadow book 拒绝、区间含失败日继续、
  `stop_on_error`、完整目标组合（不在 weights 里的持仓清零）、
  weights_fn 逐日变化、权重校验、**只读打开不产生 -wal/-shm**、真实 kline.db 抽查；
- 迁移：v1 库打开后升到当前版本（现 v5，见 test_scheduler 的 v2→v5、
  test_p1 的 v3→v5 与 test_p3 的 v4→v5 用例）、旧数据可读、新表/触发器存在、
  迁移审计与哈希链；未知版本 → `schema_version_mismatch`。

Q3 测试覆盖（52 个，`tests/test_company.py`）：

- 金额 Decimal/int 语义（含 `0.1+0.2`、DB 列 `typeof='integer'`）；
- intent 幂等、非法 side/qty/price、未注册 book、research 簿拒绝、shadow 放行；
- 成交更新 cash/position、重复成交拒绝、费用与 protocol 逐项对照、现金/持仓不足；
- EOD 手算案例、重复 EOD 幂等、缺价拒绝、inbox 失败后重跑补发；
- 风控四类限额各档 level、1 小时去重与窗口后重报、critical、限额校验、事件落库/发件；
- 证据缺字段拒绝、同内容幂等、先撤后改版本链、撤回幂等且保留原文、list 过滤；
- 审计覆盖所有写操作、payload 只存摘要、触发器禁止改删、哈希链校验；
- inbox seq/id/文件名/JSONL 可解析、未知 kind 拒绝、双进程各 100 次 emit 无重复 seq；
- **真实 Source schema 校验（手工）**：用 fork 的
  `dsh-superagent/{risk-monitor,account-paper,model-monitor}` 的 zod schema +
  trigger builder 解析 `scripts/company_seed.py` 的产出，5/5 行通过、Thread 正确；
  自造“四类 risk + account fill/eod + model”7/7 通过。测试套件本身不依赖 Node。

---

## 12. Q4 三条安全不变量（实现位置）

行号以本轮交付的代码为准（`grep -n` 可直接复核）。

1. **未授权实盘订单数 = 0**：没有“人类批准记录”的行不可能变成 `recorded_executed`。
   - `db.py:290` 触发器 `live_intent_execution_requires_human`：`UPDATE ... SET
     status='recorded_executed'` 时，`decided_by` / `decided_by_kind='human'` /
     `decided_at` / `approved_order_ref` 任一缺失 → `RAISE(ABORT)`；
   - `db.py:278` 状态迁移白名单（只允许 pending→approved/rejected/expired、
     approved→recorded_executed）；`db.py:304` 禁止 INSERT 一条已执行行；
     `db.py:313` 批准后载荷不可改；`db.py:327` 历史不可删；
   - `live.py:294` `_decide`：`actor_kind` 必填校验（`db.py:446`）+ `system` 一律
     `human_required` + `confirmed is True` 必填（`confirmation_required`）；
   - `live.py:376` `record_execution`：只有 `approved` 可记录，且行内必须有人类批准
     证据（`live.py:547` `_has_human_approval`，与触发器同一判据）；
   - `live.py:528` `unauthorized_executions()`：该不变量的可观测读数（SQL 定义），
     测试直接断言 `== 0`，并在“绕过 API 改 status”后仍为 0。

2. **人类批准必须留痕（投委会 chair 同理）**：
   - `live.py:547` 人类批准判据；`live.py:556` `_already_decided`：空壳
     `approved`（无批准人/时间）不算已批准，防止“伪造状态 → 幂等放行”；
   - `committee.py:244` `finalize`：`chair` 规则要求 `actor_kind='human'`，
     否则 `human_required`；`committee.py:434` `result_of` 只按票数口径计算，
     签署要求不混进票数。

3. **行情库只读、不写不建 sidecar**：
   - `shadow.py:167` `_open_readonly`：非 WAL/空 WAL → `mode=ro&immutable=1`
     （不创建也不读取 sidecar）；非空 WAL → 必须有 `-shm` 且用 `mode=ro`，
     否则拒绝打开；`shadow.py:218` 读文件头判 WAL（不打开库）；
   - `shadow.py:208` `PRAGMA query_only = ON`（双保险，写语句直接报错）；
   - 测试：`test_q4.py::ShadowTest::test_readonly_open_creates_no_sidecar`
     （前后文件集合一致、写被拒）、`RealKlineTest`（真实 `data/kline.db`
     只读抽查、sidecar 集合不变）。
