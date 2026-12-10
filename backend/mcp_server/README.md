# stock-classroom MCP Server（Q2–Q4，stdio）

把量化研究工作台的领域能力暴露给 DSH Agent 的 **MCP stdio 服务端**。只用 Python 标准库，
不安装/不依赖 `mcp` SDK；`stdout` 只写 JSON-RPC 协议消息，日志全部写 `stderr`。

工具面：**15 个只读 + 6 个受控写 = 21 个**。写工具只落 `data/company.db`，
每次写都由 `backend.company` 在同一事务内写审计。**L5 硬门槛**：本服务**没有**
live 意向的 approve/reject/record_execution 工具，也没有任何真实下单、券商调用、
行情库写入或凭据读取能力；人类审批只能在 Flask API 完成。

> 本目录此前是「Agent Gateway HTTP 包装器」的旧实现（依赖第三方 `mcp` 包）。
> Q2 按新需求改为 **标准库 + NDJSON**；旧实现可从 git 提交
> `512c1de` 取回，不再作为本服务的入口。

## 1. 文件

| 文件 | 职责 |
|---|---|
| `protocol.py` | JSON-RPC 2.0 编解码、错误码、协议版本协商、JSON 安全化 |
| `tools.py` | 21 个工具（15 只读 + 6 受控写）+ `TOOLS` 注册表 + 轻量 JSON Schema 校验 |
| `server.py` | stdio dispatch loop：读 stdin 行 → 处理 → 写 stdout；`main()` |
| `__main__.py` | `python -m backend.mcp_server` 入口 |
| `tests/test_mcp_server.py` | 49 个 unittest（真实子进程 + NDJSON） |
| `smoke_test.py` | 手工冒烟：initialize → tools/list → ping |

## 2. 运行

```powershell
cd "D:\小光工作区\projects\stock-classroom"
C:\Python314\python.exe -m backend.mcp_server
```

- stdin EOF → 退出码 `0`；
- 顶层未捕获异常 → stderr 打印栈，退出码非 `0`；
- 单个请求/工具异常不会杀死服务端：协议错误返回 JSON-RPC error，工具异常返回
  `{"content":[{"type":"text","text":"..."}],"isError":true}`。

## 3. 工具（15 只读 + 6 受控写）

读写边界同时体现在 `annotations.readOnlyHint`（`tools/list` 会返回）；写工具一律
`destructiveHint=false`，其中 live 意向提交、投委会开票/投票是 `idempotentHint=false`
（重复调用会新建对象或被拒绝，网关不要自动重试），finalize/证据写为幂等。

### 3.1 只读（15）

| 工具 | 参数 | 说明 |
|---|---|---|
| `sc_protocol_info` | 无 | 返回 `PROTOCOL_VERSION`、`ENGINE_VERSION`、账户/成本/涨跌停常量、`REJECT_REASONS` 枚举。数值全部 `import backend.workbench.protocol`，不在本服务复制。 |
| `sc_snapshot_describe` | `dataset?` ∈ `kline`/`fundamental`/`notices` | 探测 `data/` 下主库文件 mtime/大小；只读 SQLite 查主要表行数与日期范围。缺库/打不开返回 `available:false`，不抛。 |
| `sc_wb_list_runs` | `limit?` 默认 10（1–200） | 读 `data/workbench.db` 的 `run`，按 `created_at` 倒序；缺库返回 `available:false`。 |
| `sc_wb_get_run` | `run_id`（必填） | 读 run 元数据、`run_dir/manifest.json`、`run_metric`、产物/输入清单、裁决、最近 20 条事件。只读，不重算。 |
| `sc_data_quality_report` | 无 | 4 条已知质量提示（指数裸码污染、复权口径、停牌/涨跌停、`listed_date` 缺失）+ 只读 DB 检查证据。DB 不可用时 `check.status="unknown"`。 |
| `sc_book_state` | `book?` | GET 运行时 `.../orchestrator/api/settings`（带 `x-orchestrator-request: 1`），返回 `company.books` 摘要；可过滤单个 book；不可达返回 `available:false`。 |
| `sc_paper_account_state` | `book?` | 纸面账户快照（cash/nav/positions/updated_at）；缺省列全部账户摘要；无该账户 `available:false`。 |
| `sc_risk_report` | `book?` | 四类限额的风险读数/等级 + 未落库事件；`RiskEngine.evaluate(persist=False)`，不写 `risk_event`。 |
| `sc_evidence_list` | `state?`、`limit?` | 证据库条目（默认 20 条），可按 `accepted/rejected/pending/retracted` 过滤。 |
| `sc_audit_list` | `limit?` 默认 50 | 审计条目（payload 只含 sha256/字节数）+ 哈希链校验 `chain.ok`。 |
| `sc_live_order_intent_list` | `status?`、`book?`、`limit?` | live 意向列表（最新在前）+ 各状态计数 + `unauthorized_executions`。 |
| `sc_live_order_intent_get` | `intent_id`（必填） | 单条 live 意向（含 `decided_by`/`approved_order_ref`）；不存在返回 `live_intent_not_found`。 |
| `sc_live_intent_kpi` | 无 | live 驾驶舱 KPI：状态计数 + `total` + `unauthorized_executions`（必须 0，附 `invariant`）。 |
| `sc_committee_decision_get` | `decision_id`（必填） | 投委会决策 + 全部票 + 摘要（tally/法定人数/缺席/next）；不存在返回 `committee_not_found`。 |
| `sc_shadow_status` | `book?`、`limit?` | 影子实盘运行列表 + 摘要；给 `book` 时附 NAV 序列。只读 `shadow_run`，不跑影子、不读行情。 |

### 3.2 受控写（6）

写工具返回 `{"ok":true,...}`；失败返回 `isError:true` +
`{"ok":false,"error":{"code","message"}}`，`code` 来自 `backend.company.errors`。

| 工具 | 参数 | 说明 |
|---|---|---|
| `sc_evidence_record` | `hypothesis`/`run_id`/`manifest_hash`/`protocol_version` 等 | 登记证据（按 hypothesis 版本化）；同内容幂等，冲突 `evidence_conflict`。 |
| `sc_evidence_retract` | `hypothesis`、`reason`、`actor?` | 撤回最新证据（保留原记录）；重复撤回幂等。 |
| `sc_live_order_intent_submit` | `book`、`code`、`side`、`qty`、`price`、`reason`、`evidence_refs?`、`idempotency_key?`、`actor?` | **只创建 pending** live 意向；非 live book → `company_book_not_live`（`detail.company_code=book_not_live`，与 Flask API 对外码一致）；引用的 `committee:<id>` 必须已 approve（`committee_not_approved`）。不批准、不执行。 |
| `sc_committee_decision_open` | `topic`、`members`、`rule?`、`book?`、`actor` | 开投委会决策（members 为 `{member_id,role?,model?}` 或 id 字符串）。 |
| `sc_committee_vote` | `decision_id`、`member_id`、`vote`、`rationale`、`role?`、`model?` | 成员投票（一票定终身）；非成员 `not_committee_member`、重复 `duplicate_vote`、已收口 `committee_not_open`。 |
| `sc_committee_decision_finalize` | `decision_id`、`actor`、`actor_kind` | 按规则收口（幂等）；**`chair` 规则必须 `actor_kind=human`**，system 签署返回 `human_required`。 |

只有 `sc_live_order_intent_submit` 会创建 live 意向，且状态恒为 `pending`；
本服务**没有** approve / reject / record_execution 类工具（`tools/list` 与测试双重断言）。

SQLite 打开策略（避免只读副作用）：WAL 为空时用
`mode=ro&immutable=1`，避免普通 `mode=ro` 在 WAL 库上生成 0 字节
`-wal` 和 32 KiB `-shm`；WAL 非空（有活跃写入）时要求 `-shm` 已由写进程
创建并用 `mode=ro` 读取最新数据，缺 `-shm` 时宁可返回错误也不在 `data/`
下创建 sidecar。

## 4. 协议子集

- 传输：stdin/stdout 上每行一个 JSON-RPC 2.0 消息（UTF-8 NDJSON）。
- 方法：
  - `initialize`：回显客户端请求且受支持的 `protocolVersion`，否则回 `2024-11-05`；
    `capabilities: {"tools": {}}`；`serverInfo: {"name":"stock-classroom-mcp","version":"0.1.0"}`。
  - `notifications/initialized`：无响应。
  - `tools/list`：`{"tools":[{name, description, inputSchema}]}`。
  - `tools/call`：`{"content":[{"type":"text","text":...}],"isError":false}`；工具异常时 `isError:true`。
  - `ping`：`{}`。
  - 未知方法：`-32601`；解析失败：`-32700`；参数错误/未知工具：`-32602`。
- `id` 支持数字/字符串/null；没有 `id` 的通知不回复。

支持的协议版本：`2024-11-05`、`2025-03-26`、`2025-06-18`、`2025-11-25`。
DSH 的 MCP 客户端（SDK 2.x）在 `versionNegotiation: auto` 下会先探测
`server/discover`；本服务未实现现代协议，会返回 `-32601`，客户端据此回退到 legacy
`initialize`（这正是 SDK 的 legacy fallback 路径）。

## 5. 环境变量

| 变量 | 默认 | 说明 |
|---|---|---|
| `SC_DATA_DIR` | `<repo>/data` | 数据目录；测试可指向临时目录 |
| `SC_WORKBENCH_DB` | `<SC_DATA_DIR>/workbench.db` | 工作台运行库；只读打开 |
| `SC_ORCHESTRATOR_URL` | `http://127.0.0.1:3082` | 运行时管理 API 基址；也可直接给完整 `.../orchestrator/api/settings` |
| `SC_ORCHESTRATOR_TIMEOUT` | `3.0` | 管理 API 超时秒数（0.5–30） |
| `SC_COMPANY_DB` | `<repo>/data/company.db` | 公司账本（证据/live 意向/投委会/影子记录）；读工具缺库不建库 |
| `SC_COMPANY_INBOX` | 公司账本同目录 `company_inbox/` | 对外事件目录（由 company 层写，MCP 工具不直接写） |
| `SC_KLINE_DB` | `<repo>/data/kline.db` | 行情库；只被 `backend.company.shadow` 以只读方式打开（本服务不跑影子） |

不读取任何 token / 凭据 / 账户密钥。公司账本、行情库的读写边界由 `backend.company`
保证（`mode=ro` + `PRAGMA query_only=ON`），本服务不复制该逻辑。

## 6. 接 DSH（不改 Flask / agent_runtime）

`backend/agent_runtime/config.py` 的默认命令已经是
`[sys.executable, "-m", "backend.mcp_server"]`、cwd 为仓库根，
因此 RuntimeManager 生成的 profile patch 中应出现（等价 YAML）：

```yaml
- id: mcp-stock-classroom
  name: '@deepseek-ai/dsh-mcp-client'
  config:
    serverName: sc
    transport: stdio
    command: C:\Python314\python.exe
    args:
      - -m
      - backend.mcp_server
    cwd: D:/小光工作区/projects/stock-classroom
    toolCallTimeoutMs: 120000
```

工具在模型侧显示为 `mcp__sc__sc_protocol_info` 等。**不要**改 `backend/api/server.py`；
本服务不经过 Flask。

## 7. 测试

```powershell
cd "D:\小光工作区\projects\stock-classroom"
C:\Python314\python.exe -m unittest backend.mcp_server.tests.test_mcp_server -v
```

测试会启动真实子进程、写读 NDJSON，覆盖：initialize（版本协商/回退）、通知不回复、
`tools/list` 的 21 个工具与读写 annotations、protocol_info 常量、ping、未知方法、
非法 JSON 后进程存活、参数错误、工具异常 `isError`、资金簿不可达/本地假 API 可达、
快照缺库/临时 fixture、工作台 list/get、stdout 逐行 JSON、EOF 退出码 0。

Q3/Q4 额外覆盖（真实临时 `company.db`，不写仓库 `data/`）：

- 证据登记/撤回（幂等、冲突、审计只存摘要）；
- live 意向 submit 只产生 `pending`（`order_intent`/`fill` 均为 0）、按幂等键去重、
  非 live book → `company_book_not_live`、非 100 整数倍 → `invalid_argument`、
  未批准的 `committee:<id>` → `committee_not_approved`；
- live 意向 list/get/kpi 可读，`unauthorized_executions` 恒为 0；
- **没有任何 approve/reject/execute 类工具**（`tools/list` 名字断言 + 调用未知工具 `-32602`）；
- 投委会 majority 全流程（open/vote/get/finalize + 幂等 + 分歧留痕 + 作为 live 证据引用）、
  chair 规则 system 签署被拒（`human_required`）而 human 可签、非成员/重复投票错误；
- 影子实盘状态：临时 kline 库 + 真实 `ShadowRunner` 播种，返回 runs/summary/NAV 序列，
  且只读（`shadow_run` 行数不变）；
- 只读工具在缺库时不创建 DB/目录。

## 8. 与 MCP 规范的差异（诚实清单）

已实现：stdio NDJSON、JSON-RPC 2.0 请求/通知/错误、initialize、initialized、
tools/list、tools/call、ping、工具 `isError`、协议版本回退。

未实现/有意省略：

1. **仅 legacy 协议语义**：不实现 `2026-07-28` 现代协议的 `server/discover`、
   `_meta` 信封、cache hints 等；客户端会回退到 2024-11-05/2025 系列。
2. 仅 `tools` 能力：无 resources / prompts / logging / completion / sampling /
   roots / elicitation。
3. 无分页：`tools/list` 不返回 `nextCursor`（21 个工具一次返回）。
4. 无 `outputSchema` / `structuredContent`：工具结果统一为 text JSON。
5. 不处理 `notifications/cancelled`、`notifications/progress`；长查询会跑完，
   没有协作式取消。
6. 不支持 JSON-RPC batch（数组）；按 `-32600` 拒绝。
7. 参数校验只覆盖本服务 schema 用到的 JSON Schema 子集
   （type/required/enum/minimum/maximum/minLength/additionalProperties）；
   `maxItems`、`items` 等数组约束由 handler / company 层再校验。
8. 无鉴权：stdio 本地进程信任模型。写工具只落 `data/company.db`（证据/live 意向/投委会），
   **没有** live 意向的 approve/reject/record_execution 工具，也没有下单能力；
   人类审批仍是 Flask API 的职责（L5 硬门槛）。
9. `sc_snapshot_describe` 的行数是 `COUNT(*)` 精确值；超大库首次冷读可能较慢
   （MCP 客户端默认 120s 超时内）。日期统一归一成 `YYYY-MM-DD`。
10. `sc_data_quality_report` 的 DB 检查是启发式：指数污染用单代码
    `max(close)/min(close) > 8` 筛查，命中只说明可疑，需人工复核。
