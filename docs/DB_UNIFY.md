# DB_UNIFY — 数据库口径归一（2026-10-25）

> **一句话**：全站只保留 `stock-classroom\data\` 一套数据库；`stock-ml\data\kline.db`
> （3.2GB）经全量比对确认无独有价值（且含全零占位/指数污染），已删除；
> 唯一真实增量 `notices.db`（528 万条公告）已迁入主库并接管日常同步。

---

## 1. 背景

- 最早数据库在 `stock-classroom\data\`。
- 2026-09 为做模型，复制一份到 `stock-ml\data\`，此后两个库并行生长、各自更新。
- 2026-10-25 决策：**合并对齐 → 回归单库 → 训练/回测都读主库**。收益：口径统一 + 省空间。

---

## 2. 比对方法

脚本：`scripts/db_maintenance/`
| 脚本 | 作用 |
|---|---|
| `db_inventory.py` | 逐库逐表：行数、列数、日期列 min/max（无索引大表退化为 rowid 采样并标注） |
| `db_diff.py` | `ATTACH` 两库，用 SQL `EXCEPT` 做**精确集合差**（`ml_only` / `cls_only`），不做全表搬运 |
| `migrate_unify_db.py` | 把 stock-ml 源码里的 DB 路径字面量统一改写成主库绝对路径（幂等、可 dry-run） |

产物：`output/db_maintenance/inv_*.json`、`diff_kline_*.json`、`rewrite_applied*.json`

---

## 3. 实测差异

### 3.1 结构

| | 主库 classroom | 副本 stock-ml |
|---|---|---|
| kline.db 表数 | 67 | 55 |
| 视图 | `kline_daily` | `kline_daily` |
| 副本独有表 | — | **0 张** |
| 主库独有表 | `board_daily` `board_list` `margin_daily` `kline_monthly` `industry_pe` `holder_count` `fund_hold` `dividend`(空) `daily_basic`(空) `name_history`(空) `share_float`(空) `limit_up_pm_rollback_20261013` | — |

> 即：副本是主库的**真子集**，没有一张表是主库缺的。

结构分歧（副本更旧）：
- `kline_weekly`：副本用 `week_start` 列、仅 20,773 行；主库用 `date`、**296 万行**。
- `market_daily`：副本缺 `ld_count`/`total_count` 两列。
- `stock_list`：副本缺 `industry`/`area`/`market` 三列。

### 3.2 主库更全的表（无需动作）

`chip_distribution` +1,382,360 · `fund_flow_daily` +466,122 · `lhb_daily` +206,713 ·
`etf_daily` +52,237 · `kline_2023~2026` 各 +4.8万~8.7万 · `limit_up` +1,348 · `lhb_stock` +438 …

### 3.3 副本"独有"的行 —— 逐类定性

| 年份表 | ml_only | 定性 |
|---|---|---|
| `kline_2000..2009` | 各 228~246（合计 2,399） | **000001 行实为上证指数**（见 §3.4）→ 脏 |
| `kline_2010..2014` | 50/8/10/1/1 | 同一污染 + 零星陈旧行 → 脏 |
| `kline_2019/2020` | 4 / 7 | 单只单日陈旧行 → 脏 |
| `kline_2022..2025` | 8,491 / 38,545 / 20,276 / 5,827 | **全零占位行**：`688775` 等 211 只未上市代码，逐年 242 行 `open=high=low=close=0, volume=0`，且**多只代码数值完全相同**（688775 vs 688758 全年 242/242 一致）→ 伪造 |
| `kline_2026` | 331 | 停牌填充行（`o=h=l=c, volume=0`，如 601198 连续 13.06）→ 脏 |

统计：**全零占位 71,558 行 + 停牌填充 3,797 行**（主库同类行均为 0）。

### 3.4 000001 的指数污染（解释了一条历史已知风险）

副本 `kline_2000/2005/2009` 的 `000001` 收盘价分别为 **1406.371 / 1242.774 / 1880.716**，
正是**上证指数**当日点位（000001 同时是上证指数与平安银行代码，抓取时市场前缀错误）。
主库 `000001` 同期为真实股价（2010-01-04 close=6.13），指数单独存为带前缀代码
`sh000001`/`sz399001`/`sh000300` 等。

> 这解释了 `stock-ml/AGENTS.md` 里长期挂着的"000001 在 2026-07-15 open 从 10.30 跳到 3963"
> —— 换库后该异常不复现。

### 3.5 qfq 基准漂移：两份副本必然越走越偏

同键（code+date）行里，`kline_2009` 有 **420 行** close 不同（最大相对差 3.2%），
`kline_2015` 2,940 行、`kline_2023` 3,686 行。原因是 qfq（以最新价为基准）在除权后
会让全历史价格整体重算 —— **副本停在旧基准，主库随最新交易日重算**。
这意味着"保留副本"不是省事，而是持续制造两套不自洽的口径。

### 3.6 唯一真实增量：`notices.db`

| | 值 |
|---|---|
| 内容 | 东财全市场公告（`notices` 528 万条 / `fetch_log` 2,667 天） |
| 覆盖 | 2016-01-01 ~ 2026-10-23（本次同步补齐 10-17~10-23） |
| 大小 | 1.7 GB |
| 主库此前 | **完全没有这个数据类型** |

→ 已 `move` 到 `stock-classroom\data\notices.db`，并由 `scripts/notice_sync.py` 接管每日增量。

### 3.7 `market_daily` 的 881 行"差异"是假差异

副本用 `YYYY-MM-DD`、主库用 `YYYYMMDD`；归一化日期后 **881/881 全部命中主库**。
不需要导入，只需知道这个格式坑。

---

## 4. 执行清单（已完成）

1. 备份：`migrate_unify_db.py` 给每个被改写的源文件写了 `.bak_20261025`（验证后删除，git 亦可回退）。
2. 源码归一：**288 个文件 / 336 处字面量** → 主库绝对路径；改写后
   `py_compile` 全量通过（670 文件 0 失败）、真实编码残留检查 0 处、4 个 URI 全部可打开。
3. 公告库迁移：`stock-ml\project\linglai\output\notices.db` → `stock-classroom\data\notices.db`。
4. 接管同步：新增 `scripts/notice_sync.py`（增量、幂等、按交易日历跳过节假日）。
5. 退役写库脚本（8 个）：`apply_sina_ff` `ff_retry_forever` `update_923` `update_all_market`
   `update_ff_pool100` `update_fullmarket` `update_fullmarket_v2` `update_kline_recent`
   —— 已注入 guard，运行直接退出（加 `--i-know-this-writes-master` 才能绕过）。
6. 删除副本：`kline.db` 3,208 MB + `kline.db.bak_20260905` 1,144 MB + sidecar + 0 字节残留
   → **释放 4.25 GB**（D 盘可用 133.4 → 137.6 GB）。
7. 保留：`stock-ml\data\sim\live.db`（模拟盘状态，属模型侧，不是行情数据）。

---

## 5. 改写原理（为什么不用改调用写法）

只替换"字符串字面量"这一层就够了，因为 `ntpath` 特性：

```python
os.path.join(ROOT, "data", "D:/.../kline.db")   # -> 'D:/.../kline.db'  （绝对末段吃掉前面）
f"file:{os.path.join(ROOT,'data','D:/...')}?mode=ro"  # -> 'file:D:/...?mode=ro'
Path(x)/"data"/"D:/..."                          # -> WindowsPath('D:/...')
```

所以 429 处调用点无需逐个改写法，只把 `"kline.db"` / `"../../data/kline.db"` 这类字面量
换成绝对路径即可；文档字符串、print 文案、SQL 片段因不满足"整段是路径"的判据而一律不动。

---

## 6. 回退方法

```powershell
# 1) 恢复源码（二选一）
#    从 .bak：改写脚本保留了原始内容
#    从 git：
cd D:\小光工作区\projects\stock-ml ; git checkout -- project/linglai/scripts
# 2) 恢复公告库（若需要）
Move-Item D:\小光工作区\projects\stock-classroom\data\notices.db `
          D:\小光工作区\projects\stock-ml\project\linglai\output\notices.db
# 3) 副本 kline.db 不可恢复（已删除）；如需，从主库导出一份即可 —— 数据上无损失。
```

---

## 7. 铁律（后续 agent 必读）

1. **`stock-ml` 只读主库，不写库、不抓数**。要新数据 → 加到 stock-classroom 管线（`update_daily.py`
   或独立任务），复用 `data_manager.*` 现成函数。
2. **不要再复制数据库**。需要子集就用视图/查询，或用 `ATTACH ... mode=ro` 只读挂载。
3. 发现"两份数据不一致"，默认**以主库为准**；差异要先判断是不是 qfq 基准或日期格式造成的。
4. 大库给别的项目用，禁止 `硬链接/符号链接` 双路径访问：SQLite 的 `-wal/-shm` 是按**路径字符串**
   命名的，两个路径 = 两套 WAL = 可能读到中间态甚至损坏。**必须用同一个绝对路径**。
5. 新增数据类型：先落主库、再进管线、再进周检的鲜度表（`scripts/db_maintenance/weekly_health.py`）。
