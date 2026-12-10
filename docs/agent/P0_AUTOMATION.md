# P0 自动化补齐报告：经营调度器 / 交易日历 / 运行时自启 + 看门狗

- 日期：2026-11-04
- 背景：Q0–Q5 完成后检查发现"自动化缺口"——公司经营任务只有脚本能触发、DSH 运行时必须手点启动且崩溃不自愈、
  market-clock 周末照发。本文记录 P0 三项补齐、真实验收与剩余边界。
- 验收环境：Windows / Python 3.14 / 便携运行时 `build/agent-runtime`；开发运行时
  `D:\小光工作区\quant-company-dev`（端口 3082）、后端 5000、前端 5173。

---

## 1. 补了什么

### 1.1 公司经营调度器（新增 `backend/company/scheduler.py` + `calendar.py`）

- **交易日历**：`TradingCalendar` 复用 `shadow.RealPrices` 只读打开 `data/kline.db`；
  交易日 = 工作日 **且** 当天有行情数据（未来日期恒 False）；提供 prev/next/月末最后交易日/区间。
- **调度器**：`Scheduler.run_due/run_phase/print_due/run_forever`；后台线程入口
  `start_background/stop_background/scheduler_thread_alive`；CLI
  `python -m backend.company.scheduler --once/--loop/--print-due/--dry-run`。
- **cadence 来源**：优先读 DSH 运行时 `GET /orchestrator/api/settings` 的
  `company.cadence`（`{phase, at, enabled}`）；读不到/为空时回落默认表
  （pre_open 08:30、close 15:05、weekly 周五 15:30、monthly 月末交易日 15:30）。
- **任务与门控**：

| phase | 门控 | 动作 |
|---|---|---|
| pre_open | 交易日 | 过期 pending live 意向（TTL 默认 24h）+ 风控评估 |
| open | 交易日 | 仅风控评估（默认表不排） |
| close | 交易日 | paper 簿日终（真实收盘价）→ shadow 簿按真实价重估 → 风控评估 → 过期 live 意向 |
| weekly | 周五交易日 | `reports/weekly-<date>.json` + 审计 `weekly_report` |
| monthly | 月末交易日 | `reports/monthly-<YYYY-MM>.json` + 审计 `monthly_report` |

- **幂等/审计**：表 `schedule_run(run_key=<phase>:<date>, status ok|partial|failed|skipped, attempt, ...)`；
  ok/partial 再跑即 skipped；failed 下一 tick 重试；`--force` 忽略已执行但不绕交易日门控；
  每轮写 `schedule_run` 审计，周/月报额外审计。
- **迁移**：公司库 schema **v2 → v3**（新增 `schedule_run` + 索引，增量幂等，旧数据保留）。
- 顺手修复既有 flake：两进程同时首开新库时 `PRAGMA journal_mode=WAL` 偶发 `database is locked`
  （`db.py` 有界退避重试，10/10 通过）。

### 1.2 运行时自动启动 + 看门狗（新增 `backend/agent_runtime/watchdog.py`）

- `RuntimeWatchdog.check_once()` 状态机：
  - `manual-stop` 标记优先（用户在 UI/CLI 手动停止后不自动拉起）；
  - 进程在但健康连续失败 N 次 → `manager.restart()`；进程不在 + `auto_start` → `manager.start()`；
  - **启动宽限期**（默认 60s，`SC_AGENT_RUNTIME_WATCHDOG_GRACE`）：刚启动/重启后不把"还没 ready"当故障
    （真实验收中发现 10s 容忍度会把冷启动的 dsh 反复误杀，已修）；
  - 滑动 1 小时重启限流（默认 5 次）。
- `install_watchdog()`：进程内单例；Flask `create_app` 尾部按
  `SC_AGENT_RUNTIME_AUTO_START` / `SC_AGENT_RUNTIME_WATCHDOG` 装配（不等待 ready，失败不阻塞 API）。
- Manager：`stop(manual=True)` 写 `<stateDir>/manual-stop`，`start()` 成功清除；内部
  `restart()/upgrade()/rollback()` 用 `manual=False`，不会留下假标记。
- 桌面壳 `spawn_backend` 注入：`SC_AGENT_RUNTIME_AUTO_START=1`、`SC_AGENT_RUNTIME_WATCHDOG=1`、
  `SC_AGENT_RUNTIME_HOME=<数据目录>/agent-runtime`、`SC_COMPANY_SCHEDULER=1`。

### 1.3 market-clock 周末过滤（fork）

- 配置新增 `skipWeekends`（默认 true，面板 switch）；周六/周日不发盘前/收盘事件、不记 `lastSent`
  （周一不会补发周末的"过期事件"）。
- 新增测试：周末跳过、周一正常、开关关闭时周末照发；fork 关键 spec 56 tests 全绿。

### 1.4 接线与可观测

- `backend/api/server.py`：`SC_COMPANY_SCHEDULER=1` 时启动公司经营调度线程（daemon，
  `start_background` 幂等，`atexit` 关闭；失败只 warning，不阻塞 API）。
- 新增只读端点 `GET /api/company/scheduler`：`{thread_alive, recent_runs[]}`，驾驶舱/排障用。

---

## 2. 真实验收证据

### 2.1 调度器（临时公司库 + 真实 kline.db 只读）

```
close#1: ok | eod_paper: ok=1 skipped=0 failed=0; eod_shadow: ok=1; risk_assess: ok=2; expire_live_intents
close#2: skipped | already done（ok，attempt=1）         ← 幂等
weekly: ok | weekly_report: ok=1; path=...\reports\weekly-2026-10-30.json（4657 bytes）
schedule_run: [('close:2026-10-30','ok',1), ('weekly:2026-10-30','ok',1)]
account_day: [('2026-10-30', 100911790)]                 ← 100 股 600519 按真实收盘 1392.05 重估
audit: account_eod / event_emitted / schedule_run / weekly_report
inbox: account-paper.jsonl
```

### 2.2 产品路径（Flask 自启 + 看门狗 + 调度线程）

```
Flask 启动（env: AUTO_START=1, WATCHDOG=1, INTERVAL=10, FAILURES=6, GRACE=60, SCHEDULER=1）
→ GET /api/company/scheduler: HTTP 200 thread_alive=True
→ GET /api/company/health: schema=company-db-v3
→ runtime.json: pid=27456 started=00:45:14；GET /state: runtime=ready       ← 运行时被自动拉起

模拟崩溃：taskkill /PID 27456 /T /F
→ 00:46:03 runtime.json pid=27188；GET /state runtime=ready                ← 看门狗自愈（约 30s）
→ Flask 仍存活；调度线程 thread_alive=True
```

### 2.3 测试与构建

| 套件 | 结果 |
|---|---|
| company（52）+ Q4（37）+ bootstrap（8）+ scheduler（43） | 140 OK |
| agent_runtime（含启动宽限期/调度接线） | 137 OK |
| company API（含 `/scheduler`） | 53 OK |
| mcp_server | 49 OK |
| fork market-clock/quant-sources/bundle-patch/monitor-sources | 56 OK |
| `cargo check`（Tauri） | 通过 |

---

## 3. 现在"自动"到哪一步（诚实）

**已自动**：
1. 桌面壳启动 → Flask 启动 → DSH 运行时自动启动（portable runtime）+ 看门狗常驻；
2. 运行时崩溃/退出 → 60s 宽限内自动重启（限流 5 次/小时；手动停止优先）；
3. 公司经营调度线程每 30s 检查 cadence：交易日 pre_open/close 自动做过期、日终、重估、风控评估；
   周五自动周报、月末自动月报；结果写 `schedule_run` + 审计 + inbox（→ 监控 Source 产工单）；
4. 调度读 DSH `company.cadence`，无配置时用默认表；`--force`/`--date` 可补跑；
5. market-clock 周末不再发事件。

**仍手动/未做**（P1/P2 清单）：
1. **模型监控事件仍无生产者**（IC/衰减/漂移需要研究流水线产出指标，调度器不生成）；
2. **节假日历缺失**：节假日与"当天行情未落库"不可区分；close 15:05/weekly 15:30 是"最早时间"，
   管线晚到会先 skipped 再补跑；pre_open 08:30 实际常在数据落库后补跑；
3. **partial 算已执行**：缺价簿当天不自动重试，需 `--force`；
4. **monthly 月末恰逢假期可能漏跑**，无次月 catch-up；
5. **看门狗在 Flask 进程内**：整个后端死掉则一起死（无 Windows 服务级守护）；
   watchdog 重启限流只在内存；重启后宽限期 60s 内不判故障；
6. **无告警**：运行时重启/调度失败/风控发件失败不会主动通知（只有日志/审计）；
7. cadence 空数组 = 回落默认表（要停某相位用 `enabled:false`）；
8. 无自动备份调度、无数据保留策略、单库单写者假设不变。

---

## 4. 怎么用

```bash
# 手动补跑某天/某相位（排障与回补）
python -m backend.company.scheduler --print-due --db data/company.db
python -m backend.company.scheduler --once --phase close --date 2026-10-30 --force

# 独立常驻（不用 Flask 时）
python -m backend.company.scheduler --loop --interval 30
```

桌面壳（Tauri）启动即带全部 P0 环境变量；开发模式手动起后端时：
`SC_COMPANY_SCHEDULER=1 SC_AGENT_RUNTIME_AUTO_START=1 SC_AGENT_RUNTIME_WATCHDOG=1 python run_web.py --port 5000`。
