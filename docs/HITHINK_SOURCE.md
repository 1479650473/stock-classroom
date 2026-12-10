# HITHINK_SOURCE — 同花顺官方金融数据服务接入评估（2026-10-29）

> 用户提供：<https://gitee.com/HiThink-Tech/Financial-API>
> **结论：能用，而且是目前最值得接的外部源** —— 同花顺官方、纯脚本无二进制、MIT、
> 不限制累计调用次数，且正好覆盖我们三个空白 + 一个口径隐患。

---

## 1. 它能补我们什么（按价值排序）

| 我们的现状 | 它提供 | 价值 |
|---|---|---|
| **只有 qfq**（前复权，基准随除权漂移，历史上已因口径问题对齐困难） | **Market Dumps：全市场 10 年「未复权」日K（945 万行）+ 全历史复权事件（分红/送股/配股，5.2 万行）** | ★★★ **口径权威化**：可自算任意复权口径、校验现有 qfq，彻底解决漂移 |
| 「日K 只有 akshare 一个源」（周检长期 WARN） | 单只历史日K（官方第二源）+ 全市场 dump | ★★★ 冗余缺口直接补上 |
| 财务报表三大表：**完全没有** | `financials/income-statements`、`balance-sheets`、`cash-flow-statements`、`indicators` | ★★★ 补 P1 最大空白（需单只请求，5000 只×3 表）|
| `dividend` 空表 | dump 里的复权事件（含 `dividend_per_share`、`per_share_bonus`、`allotment_ratio`） | ★★★ 顺手填掉 |
| 指数成分历史：**没有** | `/api/a-share-index/constituents/ths-stock-list` | ★★ 当前成分可用（历史成分未确认）|
| PE/PB 只覆盖 4,111/5,554（67%） | `valuations/snapshot` 批量（100/次 → 56 次拿全市场） | ★★ 可补"当日全市场覆盖度"；**只是快照，补不了 2018 前历史** |
| 炸板 / 连板天梯 / 热榜 / 异动原因 / 集合竞价 / 打新日历 | `special-data/*`、`auction/*`、`ipo/calendar-list` | ★★ 全新数据类别 |
| 龙虎榜 | 多一个官方校验源（含机构榜/游资榜、席位明细）| ★ 校验用 |

## 2. 它给不了什么

| 我们缺的 | 它 |
|---|---|
| **分钟K / tick / Level-2** | ❌ 明确不提供（我们分钟线只有 1,211 只的老问题，它解决不了）|
| 宏观数据 | ❌ 不提供 |
| 公告原文 | ❌ 不提供（我们 `notices.db` 已有 528 万条）|
| 行业 PE 历史 | ❌ 无此接口（估值只有快照）|
| 2016 年以前的日K | ❌ dump 只给 **10 年**，单只接口窗口也 ≤10 年 → **2016 是它的边界**，正好够我们"至少到 2016"的要求；2016 前继续用 akshare 那套 |

## 3. 关键接口与硬限制（实测/文档）

| 项 | 限制 |
|---|---|
| 鉴权 | 请求头 `X-api-key`；**同花顺账号登录后免费签发** |
| 累计调用量 | **不限次数**，但有动态限流（HTTP 429 / `code=4001`）|
| 历史K线 | **单只**一次请求、**仅日线**、`[start,end]` 窗口 **≤10 年** |
| 批量接口 | 快照/估值/竞价 单次 **最多 100 个 thscode** |
| 财务报表 | 单只；`limit` **1~20 期**，或时间区间 ≤10 年 |
| 交易日历 | 单次最多 10 个自然年 |
| **Market Dumps** | 需**单独开通「全市场 dump 权限」**（`code=2003` = 未开通）；URL 是 S3 预签名，**约 5 分钟过期** |
| 端内专用（不开放外部） | 主力资金、高频动向、资讯事件库、筹码形态、ETF 净流入 —— 均**不可**通过公开 API 获取 |

### 实测记录（本机 2026-10-29）
```
GET /api/a-share/prices/snapshot         → {"code":2003,"message":"Missing X-api-key"}   HTTP 200
GET /api/a-share/prices/snapshot + 假key  → {"code":2003,"message":"Invalid or revoked API key"}
GET /api/dump/market-dumps/daily-k/download-url + 假key → 同上（端点存在，不是 404）
```
> 小差异：文档写"缺 Key 返回 2001"，实际返回 **2003 + "Missing X-api-key"**。客户端已按实际行为处理。

## 4. 安全审计（只读 clone + 静态扫描，未执行仓库代码）

| 项 | 结果 |
|---|---|
| 仓库 | `HiThink-Tech/Financial-API`，56★ / 26 members / 35 commits / tags v0.1.0~v0.1.13 |
| 许可证 | **MIT** |
| 文件构成 | 642 文件：383 `.md` + 137 `.ts` + 61 `.py`，**无任何可执行/二进制**（只有 16 张预览 jpg）|
| 危险调用 | `subprocess` 仅出现在 `python/bootstrap.py`（调 marketdb CLI）与示例；`eval/exec` 命中是正则 `.exec()`；`ctypes`/注册表/启动项 **0** 命中 |
| 外链域名 | `fuyao.aicubes.cn`(314) `registry.npmmirror.com` `github.com` `lumi.10jqka.com.cn` `o.thsi.cn` `upass.aicubes.cn` —— **全是同花顺自家域名 + npm/github**，无可疑地址 |
| **需注意** | npm CLI 有 `postinstall.mjs`（会向检测到的 Agent 目录写 Skills）。**我们不装它的 npm CLI**，只用 REST/Python，规避此行为 |
| 结论 | **低风险**（官方项目、纯脚本、MIT）；不足是没有 SECURITY.md / gitleaks 配置 |

## 5. 已经落地的代码

`backend/hithink_source.py`（最小只读客户端，已通过连通性自检）：
- `check()` → 一次报出「网络 / Key / dump 权限」三项状态
- `prices_historical / valuations_snapshot / financials / index_constituents`
- `dump_presigned_url(kind)` → `daily-k` / `daily-k-10d` / `adjustment-factors`
- 内置限流间隔（0.25s）+ 429 退避 + 统一信封解析

```powershell
# 拿到 API Key 后：
$env:HITHINK_API_KEY = "<key>"
.\.update-venv\Scripts\python.exe -m backend.hithink_source          # 三项自检
.\.update-venv\Scripts\python.exe -m backend.hithink_source --download   # 试签 dump URL
```

> Key 存放（二选一，**不要进 git**）：环境变量 `HITHINK_API_KEY`，或
> `D:\小光工作区\shared_workspace\tools\.hithink_key`（本模块自动读取）。

## 6. 需要用户做的两件事

1. **注册/登录同花顺账号 → <https://fuyao.aicubes.cn/admin> 创建 API Key**（免费）。
   把 Key 放进 `shared_workspace/tools/.hithink_key` 或告诉我，我来配。
2. **申请「全市场 dump 权限」**（`code=2003` 时找管理员开通）。
   —— 没有它也能用：单只K线/财报/估值/成分/特色数据都走普通 capability。

## 7. 建议接入顺序（拿到 Key 后）

| 批次 | 内容 | 请求量 | 产出 |
|---|---|---|---|
| **第 1 批（最有价值）** | dump：`adjustment-factors` + `daily-k` | **2 次** | 新增 `kline_unadj` + `adj_event` 两表；用事件自算 qfq，与现有 qfq 对账 |
| 第 2 批 | 财报三大表 + 指标（逐只，限流下后台跑）| ~5,000×4 | 新表 `financial_income/balance/cashflow/indicators` |
| 第 3 批 | 估值快照（56 次/日）+ 指数成分 + 特色数据（炸板/连板/热榜/竞价） | 每日几十次 | 补 PE/PB 覆盖度；新增 `special_*` 表 |
| 第 4 批 | 单只历史K线做**第二源对账**（抽 200 只×10 年） | 200 次 | 周检「日K单源」WARN 关闭 |

> 第 1 批做完，`kline` 就从"只有 qfq"升级成"原始价 + 复权事件 + 任意口径"，
> 这是这次数据治理里最高价值的一步。

---

## 8. 第 1 批实测结果（2026-10-30 凌晨，已执行）

API Key 已配（`shared_workspace/tools/.hithink_key`，不在任何 git 仓库内）；
三项自检全部 `OK` —— **包括 `dump_daily_k`，说明 dump 权限已开通，无需另外申请**。

### 8.1 下载

| dump | 大小 | 行数 | 覆盖 |
|---|---|---|---|
| `daily-k`（10 年未复权日K）| **173.5 MB** | 10,359,899 | 2016-10-31 ~ 2026-10-29，5,576 只 |
| `daily-k-10d`（近 10 交易日）| 1.0 MB | 55,676 | 2026-10-16 ~ 10-29 |
| `adjustment-factors`（全历史复权事件）| 0.3 MB | 57,709（去重后 57,706）| **1991-02-26 ~ 2026-11-06**，5,435 只 |

主键唯一性：(thscode,date_ms) 全部唯一；复权事件有 3 条同 (code,ex_date) 重复，已按求和聚合。

### 8.2 入库

| 表 | 行数 | 说明 |
|---|---|---|
| `kline_unadj` | **10,359,899** | 未复权 OHLCV + 成交额，`code` 已去掉交易所后缀 |
| `adj_event` | **57,706** | 每股分红/送股/配股比例/配股价 |

`kline.db` 体积 5,547 MB → **6,819 MB**（+1,272 MB）。导入耗时 402s。

### 8.3 对账（最重要的一步）

用「未复权价 + 复权事件」按标准公式重算前复权，与主库现有 qfq 比（300 只样本）：

| 指标 | 结果 |
|---|---|
| 中位相对误差 | **0.0374%** |
| p95 相对误差（各票中位）| **0.1002%** |
| `p95 < 0.2%` 的股票占比 | **88.0%**（264/300）|
| 最差单只 | 002322：median 0.33% / p95 1.18%（15 次除权，误差累积）|

**结论：两套数据自洽**。以后可以完全用「原始价 + 事件」自己复权（可审计、可重放），
不再依赖单一厂商的 qfq 结果；误差 0.04% 量级主要来自多次除权的舍入与分红口径差。

### 8.4 顺带修掉的数据缺口

对比发现主库相对官方源缺 **3,177 个 (code,date)**：

| 日期 | 缺口只数 |
|---|---|
| **2026-10-29** | **332**（当天只有 5,238 行，正常 5,539）|
| 2026-10-16 ~ 10-28 各日 | 34~37 |
| 更早 | 零星 |

一致性验证：10-29 重叠的 5,237 只里，`qfq close` 与 `unadj close` **中位差 0.0000%、p95 0.0000%、0 只超阈值**
—— 因为"前复权基准=最新"，最后一个除权日之后的日期两者本应相等。→ 可安全用 unadj 补。

- **可安全补：622 个**（含 10-29 的 332）
- **暂不能补：2,555 个** —— 是**整只股票在主库里完全没有数据**（约 20 余只新上市/北交所代码），
  需要先用事件因子把它们的历史整段重建（下一步）。

### 8.5 下一步

1. 用 `adj_event` 给"完全缺失的代码"整段重建 qfq（无 qfq 可标定，需从头算因子）；
2. 第 2 批：财报三大表（单只接口，限流下后台跑）；
3. 第 3 批：估值快照补 PE/PB 覆盖度、指数成分、炸板/连板/热榜/竞价；
4. 把 `daily-k-10d` 挂进每日任务，作为**日K 第二校验源**（周检「日K单源」WARN 可关闭）。

