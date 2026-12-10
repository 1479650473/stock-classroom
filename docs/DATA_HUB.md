# DATA_HUB — 数据页（数据库可视化 / 数据管道与来源）

> 2026-10-31 新增。前端入口：左侧导航 **数据**（`/data`），两个 Tab：
> **数据库**（数据资产可视化）和 **数据管道**（更新步骤 + 数据来源矩阵）。
>
> 唯一事实源：`backend/data_registry.py`（来源 / 数据类型 / 管线步骤）。
> 接口：`backend/api/blueprints/datahub.py`（`/api/datahub/*`）。

## 页面预览

**数据库页**（`/data?tab=db`）：
![数据库页](screenshots/datahub/database.png)

**数据管道页**（`/data?tab=pipeline`）：
![数据管道页](screenshots/datahub/pipeline.png)

完整长图（含 17 步时间线 + 数据来源矩阵 + 11 个来源卡片）：`screenshots/datahub/pipeline-full.png`

---

## 1. 后端接口

| 接口 | 说明 | 实测耗时 |
|---|---|---|
| `GET /api/datahub/inventory` | 全部库/表的体积、行数、数据区间、新鲜度 | **~110 ms**（读缓存） |
| `GET /api/datahub/sources` | 来源清单 + **每种数据的来源路由**（主源/备选/校验/派生/停用） | ~10 ms |
| `GET /api/datahub/pipeline` | 17 个管线步骤（含来源标签）+ 最近运行 + 退出码日志 + 定时任务 + 通知 | ~10 ms |
| `GET /api/datahub/table/<db>/<name>` | 单表详情（列定义 + 最近 20 行样本） | 0.1~0.9 s |
| `POST /api/datahub/refresh` | 请求后台重算（行数缓存 + inventory） | 立即返回 |

### 性能设计（为什么不能直接 COUNT）

实测每张表 `COUNT(*)` 的代价：

| 表 | 行数 | COUNT 耗时 | MAX(日期) |
|---|---|---|---|
| `minute.db:kline_min5` | 87,231,042 | **94.4 s** | 0.00 s（有索引）|
| `notices.db:notices` | 5,307,367 | 26.2 s | 0.00 s |
| `kline.db:fund_flow_daily` | 13,778,458 | 14.6 s | 1.04 s |
| `kline.db:kline_unadj` | 10,359,899 | 8.2 s | 0.00 s |
| `fundamental.db:fundamental` | 7,503,247 | 8.7 s | 0.68 s |

所以接口 **绝不现场 COUNT**，行数按四级来源取：

1. `sqlite_stat1`（跑过 ANALYZE）→ 估算值，标 `approx=true`；
2. `output/data_cache/row_counts.json` 持久缓存（TTL 6 小时）；
3. `MAX(rowid)` 估算（`O(1)`，仅用于"只追加"的大表；注意 `INSERT OR REPLACE` 会让 rowid 虚高，
   所以它只作为临时值，精确值由后台补）；
4. 以上都没有 → 返回 `null` + `rows_pending=true`，后台线程逐个 COUNT 并落盘，
   随后自动重建 inventory。

首次冷启动用 `scripts/build_datahub_cache.py` 预热（约 2.5 分钟，最慢的是 minute 那张 94 s）；
之后打开页面都是百毫秒级。

---

## 2. 数据注册表（`backend/data_registry.py`）

三张表结构：

```python
SOURCES    = [ {key, name, kind, desc, entry, license, status, notes} ]      # 11 个来源
CATEGORIES = [ {key, label, color} ]                                        # 8 个业务分类
DATA_TYPES = [ {key, label, category, db, tables, date_col, cadence, sla, routes[]} ]  # 27 类数据
PIPELINE   = [ {id, label, data_types, sources, tables, expect_secs, critical, note} ] # 17 步
SCHEDULES  = [ {id, label, time, entry, covers[]} ]                          # 8 个定时任务
```

`routes[].role` 语义（前端按这个分列展示）：

| role | 含义 | 例子 |
|---|---|---|
| `primary` | 主来源（日常更新用它） | 日K ← akshare；未复权K ← 同花顺 dump |
| `fallback` | 主来源失败时的备选 | 名录 ← 同花顺 meta（未接入） |
| `verify` | 交叉校验源（不写主库） | 日K ← 同花顺 daily-k-10d；复权事件 ← 通达信 xdxr |
| `derive` | 本地派生 | 涨跌停事件、周月K、复权仲裁 |
| `planned` | 已评估未接入 | fundamental ← 同花顺估值快照 |
| `legacy` | 已停用/不可用（保留避免重复踩坑） | 分钟线 ← 通达信公共服务器（bars 全空） |

维护方式：**只改这一个文件**，前端与接口自动跟随。

---

## 3. 数据库页（可视化）

| 区块 | 内容 | 技术 |
|---|---|---|
| 概览 6 块 | 库数 / 表数 / 磁盘占用 / 总行数 / 数据最新日 / 核心数据落后数 | `ui/StatTile` |
| 磁盘占用构成 | 分类 → 库的 **treemap**，面积 = 磁盘占用 | ECharts treemap |
| 行数 Top 12 | 横向条形，**对数轴**（跨 6 个数量级同屏可比） | ECharts bar + logBase |
| 核心数据新鲜度 | 27 类业务数据的最新日期与滞后（按 8 个分类分组） | — |
| 全部数据表 | 109 张表，支持搜索 / 分类筛选 / 只看落后 / 按行数或日期排序 | — |
| 表详情抽屉 | 列定义（PK 高亮）+ 最近 20 行样本 | `/api/datahub/table/...` |

## 4. 管道页（来源与步骤）

| 区块 | 内容 |
|---|---|
| 概览 4 块 | 步骤数 / 最新类数 / 最新交易日 / 最近运行状态 |
| 最近一次运行 | marker 状态、起止时间、耗时、内存快照、退出码日志（日志按成功/失败着色） |
| 告警 / 定时任务 | notifications 最近 5 条 + 8 个定时任务的时间与入口 |
| 更新步骤时间线 | 17 步，每步：来源 chip、产出表、表日期、预计耗时、新鲜度徽章、备注 |
| **数据来源矩阵** | 27 类数据 × 5 种角色（主源/备选/校验/派生/停用），悬停看具体接口；**回答"每种数据有哪些来源途径"** |
| 数据来源清单 | 11 个来源卡片：定位、许可、入口、负责的数据类型、注意事项 |

---

## 5. 当前已知的数据状态（2026-10-31 快照）

```
11 个库 / 109 张表 / 18,003 MB / 157,291,871 行
行情: 1990-12-19 ~ 2026-10-30（5,595 只）
核心数据落后: 见「数据管道 → 数据来源矩阵」实时计算
```

需要关注的落后项（由 registry 的 freshness 自动算出，不再写死）：

- `kline_unadj`：同花顺 dump 是 T+1，`最新交易日 -1` 属正常；
- `margin_daily`：两融 T+1 披露，缺当日属正常；
- `industry_pe`：历史仅 2018 起，深度不足（见 `docs/DATA_EXPANSION.md`）；
- `minute`：仅 1,211 / 5,595 只（22%），全市场分钟线缺源。

---

## 6. 相关文件

| 文件 | 作用 |
|---|---|
| `backend/data_registry.py` | 来源/数据类型/管线的唯一事实源 |
| `backend/api/blueprints/datahub.py` | 5 个只读接口 + 行数缓存/后台补算 |
| `scripts/build_datahub_cache.py` | 预热 inventory + 精确行数缓存 |
| `web/src/api/datahub.ts` | 前端类型与 fetcher（`ROLE_META` / `STATUS_META`） |
| `web/src/views/data/DataInventory.vue` | 数据库页 |
| `web/src/views/data/DataPipeline.vue` | 数据管道页 |
| `web/src/views/v6/Data.vue` | `/data` 页外壳（两个 Tab） |
| `output/data_cache/inventory.json` | 资产缓存（gitignore） |
| `output/data_cache/row_counts.json` | 行数缓存（gitignore） |
