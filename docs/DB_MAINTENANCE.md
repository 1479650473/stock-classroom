# DB_MAINTENANCE — 数据库巡检与接口冗余

> 配套：`docs/OPS_HANDOVER.md`（每日管线运维）、`docs/DB_UNIFY.md`（单库口径）。
> 本文件专讲**周期性巡检、数据源冗余、新增数据类型的接入规范**。

---

## 1. 脚本清单

| 脚本 | 用途 | 何时跑 |
|---|---|---|
| `scripts/db_maintenance/weekly_health.py` | **周检主入口**：体积/完整性/鲜度/覆盖度/异常行/管线/接口/冗余/口径 九段体检 | 每周五 21:00（计划任务） |
| `scripts/db_maintenance/db_inventory.py` | 单库盘点：表数、行数、日期覆盖 | 按需 |
| `scripts/db_maintenance/db_diff.py` | 两库精确集合差（`EXCEPT`） | 合并/对比时 |
| `scripts/db_maintenance/migrate_unify_db.py` | 把源码里的 DB 路径统一指向主库（幂等、dry-run） | 一次性（已执行） |
| `scripts/notice_sync.py` | 公告库增量同步 | 每日 18:20（计划任务） |

```powershell
cd D:\小光工作区\projects\stock-classroom
.\.update-venv\Scripts\python.exe scripts\db_maintenance\weekly_health.py            # 全量周检
.\.update-venv\Scripts\python.exe scripts\db_maintenance\weekly_health.py --no-net   # 断网/只想看库
.\.update-venv\Scripts\python.exe scripts\db_maintenance\weekly_health.py --full     # 含 minute/notices quick_check（慢 ~7 分钟）
.\.update-venv\Scripts\python.exe scripts\notice_sync.py --lookback 30
```

产物：`output/db_maintenance/weekly_YYYYMMDD.json` + `.md`；日志 `data/logs/db_weekly.log`。

退出码：`0` = 全绿或有 WARN；`1` = 有 FAIL。

---

## 2. 计划任务

| 任务名 | 时间 | 内容 |
|---|---|---|
| `StockClassroom-DailyUpdate` | 每日 17:00 | 主管线（21+ 步） |
| `StockClassroom-NoticeSync` | 每日 18:20 | 公告库增量（约 1 请求/日） |
| `StockClassroom-RunWatchdog` | 21:30 / 23:00 | 卡死检测（只检不杀） |
| `StockClassroom-DBWeekly` | **每周五 21:00** | 数据库周检 |
| `StockClassroom-FundArbSync` | 22:30 | LOF 套利独立同步 |

重新注册：`powershell -ExecutionPolicy Bypass -File scripts\db_maintenance\register_db_tasks.ps1`（幂等）。

**为什么周五 21:00**：周五主管线 17:00 起、通常 20:00 前结束；周检也会把
"管线仍在跑"报成 WARN 而不是 FAIL，重叠时不会误报。

---

## 3. 周检九段 & 判读

| 段 | 检查内容 | FAIL 处置 |
|---|---|---|
| 1 磁盘/体积 | D 盘可用、每库大小与更新时刻 | 磁盘 <20GB → 清理/扩容 |
| 2 完整性 | `PRAGMA quick_check`（默认跳过 minute/notices，`--full` 才查） | 非 ok → 立刻停写、从最近备份恢复 |
| 3 鲜度 | 16 张关键表 `MAX(date)` vs 应有交易日（两融/ETF/龙虎榜 T+1 豁免） | 见 §4 补数 SOP |
| 4 覆盖度 | 最新交易日行数 / K 线行数 = 覆盖率 | 覆盖率骤降 → 东财反爬，隔 1h 重试 |
| 5 异常行 | 全零 K 线、停牌填充、重复主键、幽灵日期 | 全零/重复 → 查写入代码；幽灵 → `DELETE ... WHERE date>kline_max` |
| 6 管线 | marker 状态、跑完复核、退出码日志 | 见 `OPS_HANDOVER.md` §5 |
| 7 接口 | 6 个 HTTP 源 + baostock 登录探活 | 单源抖动是常态，连续多周同一源红 → 换源 |
| 8 冗余 | 每种数据类型的**可用源数** | 见 §5 |
| 9 口径 | 主库之外是否还有同名库文件 | 有 → 违反单库铁律，见 `DB_UNIFY.md` §7 |

---

## 4. 鲜度豁免表（写死在 `weekly_health.py: SPECS`）

| 表 | 允许落后 | 原因 |
|---|---|---|
| `etf_daily` / `margin_daily` | 1 交易日 | 源 T+1 发布 |
| `lhb_daily` | 1 交易日 | 源 T+1 |
| `chip_distribution` | 1 交易日 | 250 天窗口重算，随 K 线 T+1 |
| `kline_{当年}` / `fund_flow_daily` / `limit_up` / `market_daily` / `board_daily` / `industry_pe` / `fundamental` / `kline_min5` / `notices` | 0 | 当日应有 |

补数请用 `OPS_HANDOVER.md` §6 的现成函数，不要手写抓取。

**覆盖度口径**（`weekly_health.py: COVERAGE`）：分母统一用"该表自家最新日的 K 线行数"，
分子用该表在**自家最新日**的去重 code 数。`fundamental` 是"按 `code%3` 轮换"——实测一个
3 日周期内是**累进**的（10-21 3623 / 10-22 2475 / 10-23 1358，3 日并集 3628），
所以按 3 日窗口合并算覆盖率，阈值 65%，且注明"天花板≈75%"。

> **已知缺口（2026-10-25 实测）**：`fundamental` 全历史只有 **5,180** 个 code 有 PE/PB，
> 而轮换实际只覆盖 **3,628** 个 → 约 **1,550 只**股票从来没有估值数据；
> 相对最新交易日 5,405 只，覆盖率 **67.1%**。不是新退化，是历史一直如此，
> 已列入 `docs/NEW_DATA_ROADMAP.md` 的数据补全项（P1：财报三大表 / 估值全市场补齐）。

---

## 5. 接口冗余矩阵（2026-10-25 实测）

| 数据类型 | 主源 | 备源 | 可用/应有 | 结论 |
|---|---|---|---|---|
| 日K线 | 东财（akshare.stock_zh_a_hist） | 新浪直连、腾讯 | 2~3 / 3 | 够 |
| ETF 日线 | 新浪 | 东财 | 1~2 / 2 | 偏弱 |
| 资金流 | 新浪 | 东财 datacenter | 2 / 2 | 够 |
| 龙虎榜 | 东财 datacenter | — | **1 / 1** | **单源** |
| 两融 | 东财 datacenter | — | **1 / 1** | **单源** |
| 北向资金 | 东财 datacenter | — | **1 / 1** | **单源（已知缺口）** |
| 新高新低 | 东财 datacenter | — | **1 / 1** | **单源（已知缺口）** |
| 涨停池 | 东财 datacenter | — | **1 / 1** | **单源** |
| 板块指数 | 同花顺 / 东财 | 巨潮 | 2 / 2 | 够 |
| 行业PE | 巨潮 | — | **1 / 1** | **单源** |
| 公告 | 东财（notice_sync） | 巨潮（未接） | 1 / 2 | 待接备源 |
| 分钟线 | baostock | 新浪（仅 8 天，不可用） | **1 / 1** | **单源** |
| 实时快照 | 东财 | 新浪 fallback | 2 / 2 | 够 |

### 5.1 补源优先级（按影响面）

1. **北向资金 / 新高新低** —— 只有东财一个源，东财被限流即当日缺失，且不可回溯。
   备选：上交所/深交所官方每日数据（北向）、同花顺板块统计。
2. **龙虎榜 / 两融 / 涨停池** —— 同属东财 datacenter。东财抖动时三者同挂。
   备选：同花顺 `data.10jqka.com.cn`（龙虎榜/涨停）、交易所官网（两融）。
3. **行业PE** —— 巨潮单源。备选：东财行业估值、申万行业PE。
4. **分钟线** —— baostock 单源（并发上限极低）。备选：付费源（Tushare 5000 积分 / 聚宽 / 米筐），
   或腾讯/东财的分钟接口（历史深度浅）。
5. **公告** —— 已双源可用，但巨潮未接。接 `cninfo` 公告查询即可补齐。

> 优先做"**每类数据至少 2 个可用源**"的验收标准写在周检 §8：`冗余 <数据类>` 连续 4 周 WARN 就开单补源。

---

## 6. 新增数据类型接入规范

1. **先落主库**：新数据放 `stock-classroom\data\<name>.db`，一张主表 + 一张 `fetch_log`。
   主键要能防重（`date, code, ...`），写入一律 `INSERT OR IGNORE`。
2. **再进管线**：写成 `scripts/<name>_sync.py`（增量、幂等、按交易日历跳过非交易日、
   单日失败重试 3 次后记日志跳过、退出码 1 表示有失败），用 `.bat` + 计划任务挂上。
3. **再进周检**：把表加进 `weekly_health.py: SPECS`（鲜度）与 `COVERAGE`（覆盖度，如适用）。
4. **再进文档**：`OPS_HANDOVER.md` 数据库清单 + 本文件 §5 冗余矩阵 + `DB_UNIFY.md` §3。

参考实现：`scripts/notice_sync.py` + `scripts/notice_sync.bat` + `StockClassroom-NoticeSync` 任务。

---

## 7. 经验（本次新增）

1. **`quick_check` 很贵**：`kline.db` 5.3GB ≈ 5 分钟，`minute.db` 8.4GB ≈ 8 分钟。
   周检默认只查小库，大库走 `--full`（建议每月一次或手动）。
2. **预建的空年表会骗过"最新年份表"逻辑**：`kline_2027` 是空表，
   按名字取"最后一张"会得到空表并误判 FAIL。取"最新**有数据**的年度表"。
3. **`os.path.join` 的绝对末段会吃掉前面**：这是本次批量改写 288 个文件的关键技巧。
4. **`Get-Content`/`Set-Content` 处理 UTF-8 中文文件会破坏内容**（PS 5.1 按 ANSI 解码）。
   改文件一律用编辑器工具或 Python `open(..., encoding='utf-8')`。
5. **代理白名单会漏域名**：本机代理对 `92.push2his.eastmoney.com` 报 `ProxyError`，
   但 `datacenter-web.eastmoney.com` 正常。探针要"先走代理、失败再绕过代理"。
6. **节假日不是抓取失败**：公告接口对非交易日返回空表/异常。用 `trade_calendar.json` 预过滤，
   否则周检/日志会被"节假日 FAIL"污染。
