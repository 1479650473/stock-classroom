# OPS_HANDOVER — 数据管线运维交接手册

> **适用对象**：接手 stock-classroom 数据管线定时任务的 agent / 工程师。
> **最后更新**：2026-10-25（交接时状态：全库完整到 10-23，审计无缺口）
> 系统架构/模块职责的权威说明是根目录 `AGENTS.md`；本手册专讲**巡检、判断、补数、排障、经验**。

---

## 0. 30 秒上手

```powershell
cd D:\小光工作区\projects\stock-classroom
.\.update-venv\Scripts\python.exe scripts\ops_check.py          # 一键巡检
.\.update-venv\Scripts\python.exe scripts\ops_check.py --json    # 机器可读(供 agent 判断)
.\.update-venv\Scripts\python.exe scripts\ops_check.py --repair  # 有缺口自动补(可能耗时长)
```

- exit code：`0` = 全部正常；`1` = 有缺口/异常（看输出末尾"发现问题"）。
- 日常无需人工干预：3 个 Windows 计划任务自动跑（见 §4）。
- 出问题：§5 定位 → §6 补数 → 再跑一次 ops_check 复核。

---

## 1. 系统总览

```
数据源(新浪/腾讯/东财/同花顺/巨潮/baostock)
   │
   ├─ update_daily.py  每日 17:00（21+ 步，见 §3）──┐
   ├─ catchup.audit/run_catchup  缺口审计与补数     ├→ SQLite 多库(data/*.db) → Flask API → Tauri 前端
   ├─ RunWatchdog  21:30/23:00（只检不杀）          │
   └─ FundArbSync  22:30（LOF 折溢价独立同步）      ┘
```

- 项目根：`D:\小光工作区\projects\stock-classroom`
- Python：`.update-venv\Scripts\python.exe`（uv 建的 venv，含 akshare/pandas/baostock/openai）
- 数据目录：`data/`（所有库 + `logs/` + `update_marker.json` + `trade_calendar.json`）

---

## 2. 数据库清单

> 大小/行数为 2026-10-25 实测；日期格式差异是坑，见 §2.1。

| 文件 | 大小 | 内容 | 关键表（行数） | 更新者 | 允许落后 |
|---|---|---|---|---|---|
| `kline.db` | 5.3GB | 行情主库 | `kline_YYYY` 年度分表（2026: 106万）· `kline_weekly` 296万 · `kline_monthly` 70万 · `stock_list` 5554 | ①⑭ | 0 交易日 |
|  |  | ETF | `etf_list` 1646 · `etf_daily` 149万 | ⑫ | **1（源 T+1）** |
|  |  | 资金流 | `fund_flow_daily` 1376万（2010-03 起） | ⑬ | 0 |
|  |  | 龙虎榜 | `lhb_daily` 24.3万（2010 起）· `lhb_stock` 近一月统计 | ⑮⑩ | 1（T+1 宽限） |
|  |  | 两融 | `margin_daily` 672万（2010-03 起） | ⑮ | **1（源 T+1）** |
|  |  | 短线市场 | `limit_up` 涨停池 · `market_daily` 涨停/跌停家数 · `north_flow` 北向 · `high_low` 新高新低 | ⑩⑱ | 0 |
|  |  | 板块 | `board_list` 465 · `board_daily` 81.8万（THS）· `sector_board` 快照 | ⑳⑩ | 0 |
|  |  | 估值/筹码/股东 | `industry_pe` 行业PE · `chip_distribution` 筹码 · `holder_count` · `fund_hold` | ⑯⑰⑲ | 0 / 季度 |
| `minute.db` | 8.8GB | 5min 分钟线 | `kline_min5` **8694万行**（1211 只 × 2020-01 起，不复权）· `minute_universe` 代码缓存 | ㉓ | 0 |
| `fundamental.db` | 759MB | 个股估值 | `fundamental` 744万（code,date,pe_ttm,pb） | ② | 快照 |
| `sim_trade.db` | 0.2MB | 模拟交易 | `accounts`/`orders`/`positions`/`trades`/`account_nav` | ③⑦⑧ | 快照 |
| `ai_trader.db` | 27MB | AI 操盘手 | `trader_profile`/`trader_decision`/`trader_memory` | ⑨（**已停用**） | — |
| `macro.db` | 3MB | 宏观 | `series`/`regime` | ⑪④ | 快照 |
| `stock_cache.db` | 1.2MB | 实时快照 | `stock_spot` 5534（**不可回溯**，东财失败时新浪回退） | ⑩ | 快照 |
| `fund_arb.db` | 144MB | LOF 套利 | `lof_list`/`lof_daily`/`fund_nav`/`fund_fee` | FundArbSync 22:30 | 0 |
| `notices.db` | **1.7GB** | **全市场公告**（2026-10-25 从 stock-ml 迁入） | `notices` **528 万条**（2016-01 起）· `fetch_log` 2,667 天 | **NoticeSync 18:20**（`scripts/notice_sync.py`） | 0 |
| `kline.db`→派生 | 30MB | **涨跌停派生链**（2026-10-25 新增） | `st_history` 2,194 区间（主板 ST）· `limit_event` **27.7 万行**（触板事件） | DeriveDaily 20:50 / DeriveWeekly 周五 20:30 | 0 交易日 |
| `kline.db`→派生 | 8MB | **停牌派生链**（2026-10-27 新增） | `suspend_history` **5,129 区间**（公告佐证 87%）· `trade_day` 2,624 交易日（含**残日标记**） | DeriveWeekly 周五 20:30 | 0 交易日 |
| `agent.db` / `alpha.db` | <1MB | 网关审计 / 因子库 | — | 按需 | — |

### 2.1 关键语义与坑

- **K线口径**：全库 qfq（基准=最新），`volume=股`、`amount=元`；写入必须落 `kline_YYYY` 分表。
- **`kline_daily` 是 UNION ALL 视图**：直接 `MAX(date)` 要扫全部年度表（~2.7s），运维查询用 `kline_{当年}`。
- **日期格式不统一**（历史原因）：
  - `YYYYMMDD`：kline/资金流/两融/ETF/行业PE/涨停/板块/情绪/分钟线
  - `YYYY-MM-DD`：`lhb_daily.trade_date`、`north_flow.date`、`high_low.date`
  - 手写 SQL 做范围过滤时注意；`catchup._table_dates` 已兼容。统计"当日行数"用等值查询最稳。
- **T+1 发布**：两融/ETF 落后 1 个交易日属正常，不要当缺口补；龙虎榜宽限 1 日。
- **幽灵日期**：部分源对"未发生/非交易日"会静默回落最近交易日，把未来日期写进表。护栏：写库前拒绝 `date > kline_max`；`catchup.ghost_dates()` 体检。
- **分钟线不复权**（原始成交价，永久有效）；分钟线只有 2020-01 起（见 §8）。
- **`stock_spot`/`sector_board` 是快照**：错过当天不可回溯。

---

## 3. 每日管线（update_daily.py，①-㉓）

| 步 | 内容 | 目标表 | 断档补齐方式 |
|---|---|---|---|
| ① | 名录刷新 + 新股全历史 + 全市场 K线增量（**动态窗口** catch_up_days） | kline_YYYY | catchup 按覆盖率算窗口（≥10 条，停机 gap 放大） |
| ①.5 | 指数全历史 + hs300.json + regime | 指数行 | 全历史重拉（自愈） |
| ② | 基本面（池每日 + 全市场按 code%3 轮换） | fundamental | 每只全历史重拉（自愈） |
| ③ | 纸面盘重算（旧版，hp=20） | paper_runs.json | 研究型重算（自愈） |
| ④ | 市场环境 regime | regime | 快照 |
| ⑤⑥ | 事件驱动池 / 个股深挖（LLM） | json/缓存 | 快照，不可回溯 |
| ⑦⑧ | 持仓守护（预览）/ 账户净值快照 | day_guard_log / account_nav | 净值可用 `snapshot_nav(date=)` 补（见 §6） |
| ⑨ | AI 操盘手决策（**已停用**） | ai_trader.db | — |
| ⑩ | 收盘市场数据：涨停（近5日+缺口）/ 北向 / 新高 / 龙虎榜统计 / 板块快照 / spot | limit_up/north_flow/high_low/lhb_stock/sector_board/stock_spot | 涨停可逐日补（仅近月有效）；spot 不可回溯 |
| ⑪ | 宏观 | macro.db | 全历史重拉 |
| ⑫ | ETF：列表 + 落后项全历史重拉 | etf_daily | 按 max 选落后（自愈） |
| ⑬ | 资金流：落后项全历史重拉 | fund_flow_daily | 按 max 选落后（自愈） |
| ⑭ | 周K/月K（最近 60 天重建，gap 放大） | kline_weekly/monthly | 窗口重建 |
| ⑮ | 龙虎榜 + 两融（近5日 + 缺口日） | lhb_daily/margin_daily | 按缺失日期 |
| ⑯ | 行业PE（巨潮，按日期可取历史） | industry_pe | 按缺失日期 |
| ⑰ | 筹码全市场（250 天重算） | chip_distribution | 全量重算（自愈） |
| ⑱ | 大盘情绪（本地派生，--days 动态） | market_daily | 重建窗口 |
| ⑲ | 股东户数/基金持仓（季度最近2期） | holder_count/fund_hold | 重拉最近期 |
| ⑳ | 板块指数（THS，recent_days 动态） | board_daily | 窗口 |
| ㉑ | 组合纸面盘 v1/rank2（逐日幂等，可回放补缺） | paper_portfolio*.json | `heal_paper_portfolio` 逐日回放 |
| ㉒ | LOF 基金套利同步 | fund_arb.db | 按各自最后日期回看 7 天 |
| ㉓ | 分钟线增量（baostock 3 进程，最近窗口） | kline_min5 | 目标日期续拉 |

> 运行顺序固定；每步都有独立 try/except。注意：**非交易日不跑 ②-㉓，只跑 catchup**（见 §4）。

---

## 4. 调度与自愈体系

### 4.1 Windows 计划任务

| 任务名 | 时间 | 作用 | 关键设置 |
|---|---|---|---|
| `StockClassroom-DailyUpdate` | 每日 **17:00** | `backend\update_daily.bat` | StartWhenAvailable（错过补跑）/ 电池不跳过 / 10h 时限 / 失败重启 2×10min |
| `StockClassroom-NoticeSync` | 每日 **18:20** | `scripts\notice_sync.bat` → 公告库增量 | 复用 17:00 之外的独立时段；1 请求/日 |
| `StockClassroom-DeriveDaily` | 每日 **20:50** | `scripts\derive_daily.bat` → 当年 `limit_event` 增量 | ~10s，幂等 |
| `StockClassroom-DeriveWeekly` | **每周五 20:30** | `scripts\derive_weekly.bat` → `st_history` + 全量 `limit_event` | ~3-4min |
| `StockClassroom-DBWeekly` | **每周五 21:30** | `scripts\db_maintenance\weekly_health.bat` | 数据库周检，见 `docs/DB_MAINTENANCE.md` |
| `StockClassroom-SimDaily` | 每周一~五 **16:30** | 模拟盘日更 + 成交对账 | 独立于主管线 |
| `StockClassroom-RunWatchdog` | 每日 **21:30、23:00** | `D:\小光工作区\shared_workspace\tools\check_daily_run.py --notify` | **只检不杀**，发现"卡在 running 的 marker"会通知 |
| `StockClassroom-FundArbSync` | 每日 **22:30** | LOF 套利同步 | 独立于主管线 |

重新注册主任务：`powershell -ExecutionPolicy Bypass -File scripts\register_daily_task.ps1`（幂等）；
数据库相关任务：`powershell -ExecutionPolicy Bypass -File scripts\db_maintenance\register_db_tasks.ps1`（幂等）。

### 4.2 bat 行为
- 失败自动等 60s 重试一次；
- 每次尝试的退出码写入 `data/logs/update_daily_exitcodes.log`（取证关键：正常 `exit=0`；无 exit 行 = 进程被树杀）。

### 4.3 marker（`data/update_marker.json`）
```
started / finished / elapsed / ok / skipped
steps{kline, etf, fund_flow, ...}   # 每步结果(失败会带 error/errors/rc)
_run_state: running|done            # 心跳用；running + 无进程 = 静默死亡
_pid                                 # 用于核对进程
audit                                # 每次启动时的缺口审计摘要
catchup                              # 非交易日/补全执行结果
freshness_recheck                    # 跑完后复核(T-DATA-01)，有缺口→ok=false
```

### 4.4 补全审计（`backend/catchup.py`）
- `audit(cal, today, marker)`：窗口 = `max(20 交易日, 距上次运行天数+5)`；
  - K线：逐日覆盖率 < 中位数×80% 判"残缺日" + 整日缺失；
  - `DAILY_TABLES`（limit_up/lhb/margin/industry_pe/market_daily/board_daily）：缺失交易日（T+1 表 grace=1）；
  - `SOFT_TABLES`（north/high_low/fund_flow/etf）：报告落后；
  - `ghost_dates()`：表内 MAX(date) > kline MAX(date) 体检。
- `run_catchup(...)`：K线动态窗口 / 逐日补日期 / 本地派生子进程 / 周月K重建 / 纸面盘逐日回放 / 分钟线增量 / **自愈类表补拉（north/high_low/ETF/资金流）**。
- 交易日：各步窗口按 gap 动态放大（同一次调用内顺带补齐）。
- **非交易日（周末/节假日）**：没有缺口→秒级跳过；有缺口→自动执行补全（含分钟线）。
- 跑完后的 `freshness_recheck` 会再审计一次；有缺口 → `ok=false` 并进通知。**这是正常的自曝机制，不是误报。**

---

## 5. 故障手册（症状 → 判断 → 处置）

### 5.1 运行"消失" / 静默死亡（最常见）
- **症状**：日志停在某步；`update_daily_exitcodes.log` 只有 start 没有 exit；marker `_run_state=running`；任务 `LastTaskResult=3221225786 (0xC000013A)`。
- **原因**：电脑关机/睡眠；或**前台 shell 被超时 tree-kill**（真实案例：2026-10-14 两次手工 run 均在 T+600s 被杀；agent 工具默认超时约 10 分钟）。
- **处置**：不要急着重跑整轮——交易日数据大多能被下一次 run 自愈；按 §6 补当日缺口即可。
- **预防**：长任务一律后台：`Start-Process ... -RedirectStandardOutput data\logs\xxx.log -WindowStyle Hidden`。

### 5.2 东财反爬（间歇性，IP 级）
- **影响步骤**：⑩（北向/新高/涨停/快照）、⑫ETF 回退、⑬资金流回退、⑮龙虎榜/两融、⑯行业PE、⑰筹码。
- **症状**：步骤 0 行 / `errors=N` 全失败 / 日志 `HTTPSConnectionPool(...datacenter-web.eastmoney.com...)` 或 `Connection aborted`。
- **判断**：单请求探测（§6.4）。
- **处置**：等 **30-120 分钟**再补；不要连续猛打（会加重封禁）。spot 已有新浪回退；资金流/ETF 主源是新浪，通常不受东财影响。

### 5.3 新浪批量限流
- **症状**：资金流/ETF 全量补拉中后段速度骤降、失败增多（限流窗口数分钟）。
- **处置**：降低并发（ETF 6、资金流 8）；一次补不完就分批/隔天；函数自带时间预算，会自动放弃剩余。

### 5.4 baostock 限流（10001011「请求的用户过多」）
- **原因**：同 IP 并发会话过多（>3-4 个进程/频繁登录）。
- **处置**：`rebuild_minute_baostock.py` 已内置登录门（每 5 分钟重试）+ 断线重连 + 失败重试轮次；**并发 ≤3**；被限时等 30 分钟~数小时（夜间/次日通常恢复）。

### 5.5 幽灵日期
- **症状**：某表最新日期 > K线最新交易日（源对非交易日静默回落）。
- **处置**：删除未来日期行（`DELETE FROM <表> WHERE <dcol> > '<kline_max>'`）；已有三道写入护栏，正常不会再出现。

### 5.6 日期格式混存
- `lhb_daily.trade_date` 是 `YYYY-MM-DD`，其余多为 `YYYYMMDD`。手写 SQL 时先 `PRAGMA table_info` + `SELECT * LIMIT 1` 确认。

### 5.7 大库慢查询
- `kline_daily` 视图 `MAX(date)` 慢 → 用 `kline_{年}`；
- `fund_flow_daily`（1376万行）无 date 索引 → 别 `COUNT/MAX(date)` 全表；用流动票 `WHERE code IN (...)`（走 code 索引）；
- `minute.db` 的 `SELECT DISTINCT code` 要扫 8694 万行（3-5 分钟）→ 已建 `minute_universe` 缓存表，脚本自动用。

### 5.8 py_mini_racer / V8
- 多线程并发构造 MiniRacer 会 **native 崩溃整个进程**；批量一律多进程（每进程独立 V8）。`update_daily` 内已有随机分散限流。

### 5.9 端口/桌面版
- 5000 端口被桌面版冻结后端 `stock-api.exe` 占用时，开发请用 `python dev.py --kill`；桌面版后端是旧构建，改 Python 不生效。

### 5.10 磁盘
- `minute.db` 每交易日 +30-50MB（现 8.8GB），kline.db 5.3GB。磁盘 <20GB 需告警/清理。

---

## 6. 补数 SOP（可直接复制）

> 路径均在项目根目录执行。补数函数都**幂等**（INSERT OR REPLACE），可重复跑。

### 6.1 一键巡检 + 自动补
```powershell
.\.update-venv\Scripts\python.exe scripts\ops_check.py --repair
```

### 6.2 按照审计结果补（等价用法，可控）
```powershell
.\.update-venv\Scripts\python.exe -c "import sys,json; sys.path[:0]=['.','backend']; from backend.catchup import audit,run_catchup; cal=set(json.load(open('data/trade_calendar.json',encoding='utf-8'))); a=audit(cal,'2026-10-25','data/update_marker.json'); print(a['missing_total']); print(run_catchup(a,cal,'2026-10-25'))"
```

### 6.3 分表补数
```powershell
# ETF（落后存量全历史重拉，约 8-15 分钟）
.\.update-venv\Scripts\python.exe -c "import sys; sys.path[:0]=['.','backend']; from data_manager import update_etf_kline; print(update_etf_kline(workers=6, budget_secs=1800))"

# 资金流（只挑落后股票，全市场约 15-25 分钟；新浪限流时会提前结束，隔天再补）
.\.update-venv\Scripts\python.exe -c "import sys; sys.path[:0]=['.','backend']; from data_manager import update_fund_flow; print(update_fund_flow(workers=8, budget_secs=2400))"

# 北向 / 新高新低（秒级，全历史覆盖）
.\.update-venv\Scripts\python.exe -c "import sys; sys.path[:0]=['.','backend']; from data_manager import cache_north_flow_from_akshare, cache_high_low_from_akshare; print(cache_north_flow_from_akshare(), cache_high_low_from_akshare())"

# 龙虎榜（某日/区间）
.\.update-venv\Scripts\python.exe -c "import sys; sys.path[:0]=['.','backend']; from data_manager import update_lhb_range; print(update_lhb_range('20261023','20261023'))"

# 两融（指定日期列表，T+1 才有数据）
.\.update-venv\Scripts\python.exe -c "import sys; sys.path[:0]=['.','backend']; from data_manager import update_margin_dates; print(update_margin_dates(['20261022','20261023']))"

# 行业PE（巨潮按日期可取历史）
.\.update-venv\Scripts\python.exe -c "import sys; sys.path[:0]=['.','backend']; from data_manager import cache_industry_pe; print(cache_industry_pe('20261023'))"

# 涨停池（仅近月日期有效；更早会返回 0，属正常）
.\.update-venv\Scripts\python.exe -c "import sys; sys.path[:0]=['.','backend']; from data_manager import cache_limit_up_from_akshare; print(cache_limit_up_from_akshare('20261023'))"

# 大盘情绪（本地K线派生，N 天）
.\.update-venv\Scripts\python.exe scripts\rebuild_market_daily.py --days 15

# 板块指数（THS，最近 N 天）
.\.update-venv\Scripts\python.exe -c "import sys; sys.path[:0]=['.','backend']; from data_manager import update_board_daily; print(update_board_daily(recent_days=15, workers=8))"

# 周K/月K（最近 N 天重建）
.\.update-venv\Scripts\python.exe -c "import sys; sys.path[:0]=['.','backend']; from data_manager import rebuild_period_kline; print(rebuild_period_kline(recent_days=120))"

# 分钟线增量（最近 N 天；后台跑！）
.\.update-venv\Scripts\python.exe scripts\rebuild_minute_baostock.py --freq 5 --source minute --recent-days 12 --procs 3 --wait-max-min 120

# 组合纸面盘补缺（两个 tag 都跑）
.\.update-venv\Scripts\python.exe -c "import sys; sys.path[:0]=['.','backend']; from backend.catchup import heal_paper_portfolio; print(heal_paper_portfolio('')); print(heal_paper_portfolio('rank2'))"

# 账户净值补某日（周末无交易时可补：用当前持仓估值=最近收盘）
.\.update-venv\Scripts\python.exe -c "import sys; sys.path[:0]=['.','backend']; from trade_engine.engine import TradeEngine; e=TradeEngine(); print([e.snapshot_nav(a['id'], date='2026-10-23') for a in e.list_accounts()])"
```

### 6.4 数据源连通性探测
```powershell
.\.update-venv\Scripts\python.exe -c "import requests,time; UA={'User-Agent':'Mozilla/5.0'}; tests=[('东财datacenter','https://datacenter-web.eastmoney.com/api/data/v1/get?reportName=RPT_LHB_BOARDDETAIL&pageSize=1'),('东财push2his','https://92.push2his.eastmoney.com/api/qt/stock/kline/get?secid=1.600036&klt=101&fqt=1&beg=20261001&end=20500101&fields1=f1&fields2=f51,f53'),('新浪资金流','https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/MoneyFlow.ssl_qsfx_zjlrqs?daima=sh600036')]; [print(n, requests.get(u,headers=UA,timeout=10).status_code) for n,u in tests]"
```

### 6.5 补完必须校验
- `scripts\ops_check.py`（MAX 日期 + 缺口 + 进程 + 磁盘）；
- **重要**：`MAX(date)` 到了≠覆盖完整（真实案例：资金流 10/23 曾 2995/5200）。关键表再查当日行数：
```powershell
.\.update-venv\Scripts\python.exe -c "import sqlite3; c=sqlite3.connect('data/kline.db'); print(c.execute(\"SELECT COUNT(*) FROM fund_flow_daily WHERE date='20261023'\").fetchone())"
```

---

## 7. 交接注意事项（Do / Don't）

### 经验教训（都是踩过的坑）
1. **判断"跑没跑完"看三样**：marker（finished/ok/_run_state）+ 日志尾 + `update_daily_exitcodes.log`；**exit=0 不等于数据完整**（bat 重试、部分步骤失败都可能是 0）。
2. **长任务永远后台跑**：前台 shell 在 agent 工具里会在超时点 tree-kill（10/14 两次 600s 被杀、无退出码）。
3. **先区分 T+1**：两融/ETF 落后 1 交易日是正常的，别当缺口补。
4. **补数只用现成函数**：`data_manager.*` / `catchup.*` 自带重试、时间预算、源回退、幂等；不要手写抓取循环。
5. **东财是最脆的源**：IP 级间歇封，猛拉一天进黑屋（冷却 0.5~4h）；批量失败后别连打。
6. **新浪"全历史"接口对批量敏感**：资金流/ETF 全市场补拉会触发限流；慢就降并发/等窗口。
7. **baostock 并发上限很低**：≤3 进程、每进程只登录一次、断线退避；中盘域全量 8183 万行约 20 小时。
8. **py_mini_racer 多线程必崩**（native），必须多进程。
9. **大库查询讲技巧**：kline_daily 视图 MAX 慢（用年度表）；fund_flow 无 date 索引（用 code 前缀）；minute DISTINCT 慢（用 minute_universe）。
10. **表结构不统一**：`lhb_daily.trade_date` 横线格式；写 SQL 前先确认。
11. **幽灵日期**：源会给未发生日期回落最近交易日；写入护栏已有，人工导入时要自己挡。
12. **MAX(date) 不代表覆盖**：补完全市场类数据要查当日行数/覆盖数。

### 硬性约束
- **不要并发跑两个 update_daily**（会互相踩 DB 与源限流）；任务已设 IgnoreNew。
- **不要猛打数据源**；批量前想清楚量级与并发。
- **不要手改 `data/` 下正在使用的库结构**；新增表走代码。
- **git**：工作区常有其他工作线的未提交改动（多 agent 协作）。只 `git add` 自己改的文件；临时 `_*.py` 不入库；`data/` 整目录 gitignored。
- **PowerShell 5.1 编码坑**：复杂命令写成 `.py` 文件执行；`.ps1` 用纯 ASCII；内联 `-c` 不要塞中文；输出中文会乱码属显示问题（不影响数据）。
- **备份**：`G:\stock-date` 有旧数据备份（2026-09 快照）；`minute.db` 无备份，重要操作前想清楚。

---

## 8. 已知限制（不要重复调研）

- **分钟线 2016-2019 拿不到**：免费源全部试过——baostock 2020-01 起（5/15/30/60min，无 1min）；新浪 1min 仅 ~8 天；腾讯 ~320 根；东财反爬且浅；通达信公共服务器全空；雪球需登录。要 2016 起只能付费（Tushare 5000 积分 / 聚宽 / 米筐）。
- **北向/新高新低只有东财源**，无备胎（高可用性弱）。
- `stock_spot`/`sector_board` 是快照，错过不可回溯；新闻/事件池/个股深挖只当日。
- **Tushare 免费不可用**（120 积分限频 1次/小时；概念/十大股东等需 2000 积分）；token 存 `backend/configs/settings.json`；框架留在 `backend/tushare_source.py`+`scripts/rebuild_tushare.py`。
- **AI 操盘手已停用**（配置层，可逆）。
- 龙虎榜统计 `lhb_stock` 是"近一月"滚动，不是逐日历史。
- 筹码是全市场 250 天快照重算，不是历史序列。

---

## 9. 关键文件地图

| 文件 | 作用 |
|---|---|
| `backend/update_daily.py` | 每日管线（①-㉓）+ 关键步骤判定（T-DATA-01）+ 后复核/幽灵日期 |
| `backend/catchup.py` | 补全审计/自愈（audit / run_catchup / ghost_dates / heal_paper_portfolio / minute_status） |
| `backend/data_manager.py` | 全部表操作：K线/ETF/资金流/龙虎榜/两融/行业PE/板块/筹码/涨停/北向/新高/spot |
| `backend/akshare_source.py` | 数据源封装：3 源回退、坏源健康缓存、硬超时 |
| `backend/resilience.py` | akshare 限流分散（随机间隔） |
| `scripts/ops_check.py` | **巡检**（--json / --repair） |
| `scripts/db_maintenance/weekly_health.py` | **数据库周检**（九段体检，见 `DB_MAINTENANCE.md`） |
| `scripts/db_maintenance/db_inventory.py` / `db_diff.py` | 单库盘点 / 两库精确集合差 |
| `scripts/db_maintenance/migrate_unify_db.py` | 源码 DB 路径统一指向主库（已执行，见 `DB_UNIFY.md`） |
| `scripts/db_maintenance/register_db_tasks.ps1` | 注册 NoticeSync / DBWeekly 计划任务 |
| `scripts/notice_sync.py` | 公告库增量同步（东财全市场公告 → `data/notices.db`） |
| `scripts/derive_st_history.py` | 公告 → `st_history`（主板 ST 区间），供涨跌停派生用 |
| `scripts/derive_suspend_history.py` | K 线缺行 + 公告佐证 → `suspend_history` + `trade_day`（残日标记） |
| `backend/tradable.py` | 停牌/残日只读接口（`is_suspended` / `is_good_day` / `annotate`） |
| `docs/SUSPEND.md` | 停牌派生链：判定口径（完整日门槛）/ 校验 / 坑（北交所）/ 用法 |
| `scripts/derive_limit_events.py` | `kline` + `st_history` → `limit_event`（涨跌停触板事件，277 万→27.7 万行） |
| `backend/limit_price.py` | 涨跌停只读接口（`annotate()` 给回测 DataFrame 加触板标记） |
| `docs/LIMIT_PRICE.md` | 涨跌停派生链：规则/口径/校验/用法/局限 |
| `scripts/register_daily_task.ps1` | 注册/修复计划任务（错过补跑/电池/10h） |
| `scripts/rebuild_minute_baostock.py` | 分钟线全量+增量（登录门/重连/续拉/minute_universe） |
| `scripts/rebuild_market_daily.py` | 大盘情绪（本地派生，--days） |
| `scripts/rebuild_period_kline`（data_manager 函数） | 周月K重建 |
| `scripts/check_data_health.py` | K线口径/格式体检（专项） |
| `data/update_marker.json` | 上次运行 marker |
| `data/logs/update_daily_*.log` / `_stderr_*` / `update_daily_exitcodes.log` | 运行日志/退出码 |
| `data/logs/step_*.log` | 子步骤日志（chip/market_daily/holder/minute） |

---

## 10. 建议的定时巡检排程（给接手的 agent）

| 时间 | 动作 |
|---|---|
| 每日 **18:30** | `ops_check.py --json`：exit≠0 则 `ops_check.py --repair`，再跑一次确认；失败发通知 |
| 每日 **22:45**（FundArbSync 后） | `ops_check.py` 复核（基金套利表） |
| **每周五 21:00** | `scripts\db_maintenance\weekly_health.py`（已注册 `StockClassroom-DBWeekly`）：九段体检 → `output/db_maintenance/weekly_YYYYMMDD.{json,md}`；见 `docs/DB_MAINTENANCE.md` |
| 每周末 | 翻 `data/logs/db_weekly.log` 的 FAIL 段；`--full` 做一次全库 quick_check（含 minute/notices） |
| 每月 | `scripts/check_data_health.py`（K线格式/口径）+ 覆盖率抽查 |

**巡检哲学**：先取证（marker/日志/exitcodes）→ 再判断（T+1 还是真缺口）→ 再补数（现成函数/后台跑）→ 最后复核（ops_check 归零）。
