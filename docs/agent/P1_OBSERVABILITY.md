# P1 可观测与可靠性报告：告警中心 / 发件 outbox / 看门狗可观测 / 驾驶舱展示

- 日期：2026-11-04
- 背景：P0 补齐了"自动跑"（调度器 + 运行时自启/看门狗），但**坏消息没有出口**：
  调度失败/发件失败/运行时重启只写日志；发件一失败事件就丢；驾驶舱看不到调度与看门狗状态。
- 本报告记录 P1 的落地、真实验收与剩余边界。

---

## 1. 交付内容

### 1.1 告警接入现有通知中心（`backend/company/alerts.py`）

不另造存储：复用 `backend/notify.py`（`data/notifications.json` + NotifyBell + `/api/notify/*`），
告警一律 `kind="company"`，`extra.code` 标识类型，notify 自身 5 分钟节流防刷屏。

| 告警码 | 级别 | 触发点 |
|---|---|---|
| `SCHEDULE_FAILED` | error | 调度 phase 结果 failed |
| `SCHEDULE_PARTIAL` | warn | 调度 phase 结果 partial（缺价/单簿失败） |
| `LIVE_INTENT_EXPIRED` | info | 调度器实际过期了 pending live 意向（>0） |
| `RISK_EMIT_FAILED` | error | 风控事件发件失败（事件已留 outbox） |
| `OUTBOX_FAILED` | error | outbox 重试 10 次仍失败（终态） |
| `WATCHDOG_EVENT` | info/warn/error | 看门狗自动启动(info)/重启(warn)/失败(error) |

`emit()` best-effort：notify 抛任何异常都吞掉（返回 `{ok:false}`），绝不让告警拖垮主流程；
`import backend.company` 不导入 notify（延迟导入），纯公司库用法不碰 `data/`。

### 1.2 发件 outbox 重试（`backend/company/outbox.py` + inbox 集成）

- inbox 写 JSONL 失败时：**先入 outbox（payload = 已分配 seq/id 的完整信封）再原样抛错**；
- 表 `outbox`（schema **v3 → v4**，增量幂等迁移）：
  `kind, payload_json, status pending|sent|failed, attempts, next_attempt_at, last_error, ...`；
- 调度器每 tick 先 `flush`（即使当天没有 phase 到点也补发）；`--flush-outbox` CLI 可手动补；
- 成功 → sent（终态不重发）；失败 → 退避 30/60/…/270s；10 次失败 → failed + `OUTBOX_FAILED` 告警；
- **补发不重新分配 seq/id**（不碰 counters、不重复审计），Source 按 id 去重；
- at-least-once（崩溃窗口可能重发同一条，同 id 可去重），绝不"标 sent 但文件没有"。

### 1.3 看门狗可观测（`GET /api/agent_runtime/watchdog`）

只读返回：`installed / running / auto_start / interval / failures_before_restart /
max_restarts_per_hour / startup_grace / last_result(action,reason,at,last_action_at) /
recent_restarts_count / manual_stop`；未安装返回 `{installed:false}`。
看门狗实际 start/restart 及失败时 best-effort 写公司通知（start=info、restart=warn、失败=error）。

### 1.4 公司告警聚合（`GET /api/company/alerts?limit=&unread_only=`）

从通知中心取最近 300 条 → 过滤 `kind=="company"` → `{items, unread}`；通知存储异常 → 503
`company_alerts_unavailable`（不 500、不碰公司库）。

### 1.5 驾驶舱展示（只在前端，Vite 热更新生效）

- **页级告警条**：存在未读 warn/error 公司告警时顶部显示（error 红 / warn 黄），点击跳「设置/诊断」，
  × 关闭只记本会话（sessionStorage）；
- **KPI 新增「未读告警」卡**：0 时弱化，error/warn/info 分别着色；
- **设置/诊断 → 自动化与告警**：
  - 调度器：线程徽标 + `recent_runs` 表（run_key/phase/date/status/attempt/started_at，状态着色）；
  - 看门狗：installed/running、auto_start、interval/failures/grace/近 1h 重启数、上次动作+时间+原因、
    manual_stop；未安装给 `SC_AGENT_RUNTIME_WATCHDOG=1` 提示；
  - 最近公司告警列表（级别/时间/title/detail/code，空态说明）。

---

## 2. 真实验收（不是单测）

### 2.1 告警端到端（真杀进程）

```
杀运行时 pid=32580 → 看门狗约 30s 内重启 pid=29188 并 ready
GET /api/company/alerts → count=1
  [info] 看门狗已自动启动运行时 | WATCHDOG_EVENT
GET /api/agent_runtime/watchdog → installed=True running=True interval=10 grace=60
```

### 2.2 outbox 端到端（真实磁盘故障 → 恢复补发）

临时公司库 + 把 inbox 路径堵成"普通文件"（真实写入失败）：

```
close phase: ok（明细含 outbox: sent=0 pending=…）
outbox 行: (1, account, pending, attempts=1) (2, sent) (3, sent)
flush#1: {'sent': 2, 'pending': 1}          ← 第 1 条 30s 退避
等待 35s → flush#2: {'sent': 1, 'pending': 0}
inbox/account-paper.jsonl: 3 行，seq = [2, 3, 1]（原 seq/id，不重排）
```

### 2.3 最终服务状态

```
GET /api/company/health        → schema=company-db-v4
GET /api/company/scheduler     → thread_alive=True
GET /api/agent_runtime/watchdog→ installed=True running=True
GET /api/company/alerts        → count=1 unread=1
运行时自动拉起 pid=9144 ready（Flask 启动触发）；前端 Vite ✅
```

### 2.4 测试

| 套件 | 结果 |
|---|---|
| company（52）+ Q4（37）+ bootstrap（8）+ scheduler（43）+ **P1（44）** | **184 OK** |
| agent_runtime（137 + 11） | **148 OK** |
| company API（53）+ P1 API（11） | 64 OK |
| mcp_server | 49 OK |
| 前端 `npm run build` | vue-tsc 0 错误，vite 成功 |

---

## 3. 剩余边界（诚实，P2/后续）

1. **通知中心是文件 + 500 条窗口**：`list_alerts`/unread 只看最近 500 条；无确认/静默/升级；
   前端公司页不提供"标记已读"（走全局通知铃铛）；
2. **告警节流在进程内**：后端重启清零；多进程各算；
3. outbox at-least-once（崩溃窗口重发同 id）；与公司库同盘；failed 终态无 admin 重放 CLI；
4. 只覆盖 risk/account/model 三类 inbox，告警/报表/审计不走 outbox；
5. `paper.end_of_day` 重跑补发与 outbox 补发是两条路径，可能同日两条 eod（同 thread，Source 归并）；
6. schema v4 单向（v3 旧代码打不开 v4）；
7. 看门狗 restart 告警为 warn（自愈成功也会黄条）——如嫌打扰可降 info；
8. 仍是**事件/时间驱动**：模型监控事件无生产者、节假日历缺失（见 P0 报告）；
9. **DSH 侧 Channel 回复仍缺**（worker 结论不回驾驶舱）——下一批 P1b/P2；
10. 首启的 DSH 章程/sources 配置尚未产品化自动写入（目前依赖 `quant_company_bootstrap.py`）——P2 交付项。

---

## 4. 文件索引

- 公司层：`backend/company/{alerts,outbox}.py`；`inbox.py`（拆分构造/写入）、`scheduler.py`（flush+告警）、
  `risk.py`（发件失败告警）、`db.py`（v4）、README（§3.12/§5.8/§10.3）
- API：`GET /api/agent_runtime/watchdog`、`GET /api/company/alerts`
- 前端：`web/src/api/company.ts`、`views/Company.vue`、`views/company/SettingsTab.vue`、`shared.ts`、`company.css`
