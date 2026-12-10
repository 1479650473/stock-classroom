# 同花顺客户端 HTTP 接口逆向结果（2026-11-06）

> **来源**：从 `E:\software\gp\ths\同花顺\hexin.exe`（UPX 加壳）脱壳后用 Ghidra 12.1.4 分析 +
> 直接提取字符串，得到 **590 个 URL（其中 10jqka.com.cn 540 个）**，并实测了其中一批**免登录可访问**的 JSON 接口。
>
> ⚠️ **合规提示**：这些是**同花顺客户端内部未公开接口**，没有文档、没有 SLA、可能随时变更或限流；
> 程序化调用可能违反同花顺服务条款。**仅建议用于个人研究/一次性取数，不要作为生产数据源，更不要对外分发数据。**
> 生产环境请用同花顺官方 API（我们已接入 fuyao）或授权数据源。

## 已实测可用的接口（2026-11-06，无 cookie / 无登录态）

| 数据 | 接口 | 实测结果 |
|---|---|---|
| **人气榜 Top100** | `GET https://apigate.10jqka.com.cn/d/platform/clientapi/popularity/v1/get_rank_hundred?type=1` | ✅ 200，返回 `rank_top[]`（market/code/rank/rank_change）|
| **基金持仓列表** | `GET https://apigate.10jqka.com.cn/d/platform/fund/hold/v1/fund_hold_list` | ✅ 200，`data.list[]`（code/value），**正好补我们空着的 fund_hold 表** |
| 基金持仓最新期 | `GET .../d/platform/fund/hold/v1/newest_period` | ✅ 200，`{year:2026, src:1}` |
| 基金热门主题 | `GET .../d/platform/fund/themes/v1/hot_themes` | ✅ 200，35 条（block_code/基金/简介）|
| **概念总表** | `GET http://basic.10jqka.com.cn/concept/v2/open/api/pc_concept/subordinate/v1/total_list` | ✅ 200，概念名 + `index_code`（885xxx/886xxx）+ market_id + 子概念 |
| 指数→ETF 映射 | `GET http://zx.10jqka.com.cn/globalindex/global/etfs?indexcode=000300&market=1` | ✅ 200，fundCode 列表 |
| **个股 F10 摘要** | `GET http://basic.10jqka.com.cn/api/stockph/simpleF10Data.php?code=600519` | ✅ 200，行业/地域/主营/… |
| 科创板同业对比 | `GET http://basic.10jqka.com.cn/api/stock/clientKcb.php?cate=competeStock&code=688981` | ✅ 200，stock_info + competition_stocks |
| **龙虎榜列表** | `GET http://client.10jqka.com.cn/clientlhb/cjpk/stocklist?date=2026-11-05` | ✅ 200，当日上榜股票列表 |
| **连板/涨停历史** | `GET https://client.10jqka.com.cn/lmpstc/stock/historyList?startDate=2026-10-01&endDate=2026-11-05&type=limitUp&column=1&order=0` | ✅ 200，含 gains/price/closeRatio/avgNextGains/nextHighOpenRate 等 |
| 连板数据日期 | `GET https://client.10jqka.com.cn/lmpstc/data/date` | ✅ 200，marketStatistic/continuous 日期 |
| 市场事件 | `GET https://client.10jqka.com.cn/lmpstc/marketevent/getEvent?start=2026-11-01&end=2026-11-05&orderby=date&order=desc` | ✅ 200，事件列表 |
| 停牌查询 | `GET https://apigate.10jqka.com.cn/d/hq/suspension/get` | ⚠️ 参数缺失（需补参）|
| 停牌区间 | `GET https://extquota-h.10jqka.com.cn/d/platform/transaction-suspension/marker/dayk/v1/get_flutuate_suspend_range` | ⚠️ 参数缺失 |
| 指数成分/全球指数 | `http://zx.10jqka.com.cn/globalindex/astock/stocks?indexcode=000300&market=1` | ⚠️ 返回空，需正确参数 |

## URL 分布（540 条，按域名）

| 域名 | 条数 | 说明 |
|---|---|---|
| www.10jqka.com.cn | 59 | 官网页面/活动 |
| zx.10jqka.com.cn | 46 | **数据接口大户**（F10/公告/指数/ETF/龙虎榜入口等）|
| apigate.10jqka.com.cn | 36 | **API 网关**（人气/基金/概念/停牌/连板/公式）|
| client.10jqka.com.cn | 30 | **连板/涨停历史、龙虎榜、客户端页面** |
| ai.10jqka.com.cn | 29 | AI 问财/推荐/题材 |
| activity.10jqka.com.cn | 19 | 活动页 |
| upass/auth | 17+ | 登录/鉴权 |
| 其他（dq/erup/t/vis/drawline/eq/adm/news…）| — | 行情/埋点/绘图/广告等 |

## 提取方法（可复现）

1. `upx -d hexin_packed.exe -o hexin_unpacked.exe`（15.88 MB → 43.37 MB）
2. Ghidra 12.1.4 分析（禁用 `Decompiler Parameter ID` / `Aggressive Instruction Finder` 提速）：
   `REA_GHIDRA_STARTUP_TIMEOUT_MS=3600000` → **264,708 函数 / 43,408 字符串**
3. 直接对脱壳 exe 提取 ASCII/UTF-16 字符串 → 正则抽 URL → 540 条 10jqka 域名接口
4. 对候选接口做**只读 GET 探测**（带普通浏览器 UA + Referer，无 cookie）

## 建议

- **短期**：如果要用，只接**稳定、低频**的少数接口（基金持仓、概念总表、人气榜），加缓存+限频+失败降级，
  并在数据页来源矩阵里标注「非公开接口/易变」；
- **中期**：这些接口的能力与同花顺官方 API（我们已接入的 fuyao）有重叠，**优先用官方**；
- **不要**：批量高频抓取、绕过登录/付费墙、把数据对外分发。

## 已接入管线（2026-11-06）

选了几类**稳定、低频、结构化**的接口落库（`data/ths_client.db`），其余只做能力记录：

| 表 | 内容 | 规模（首次回填）|
|---|---|---|
| `ths_popularity_rank` | 人气榜 Top100（rank/market/code/rank_change）| 100 条/日 |
| `ths_limit_history` | 涨停/跌停/连板历史（涨跌幅、连板数、封板率、平均换手、次日溢价、连板区间）| **2,304 行 / 30 个交易日 / 1,105 只**（limitUp 1,770 / limitDown 494 / continuous 40）|
| `ths_lhb_list` | 龙虎榜当日名单 | 58 条/日 |
| `ths_concept` | 同花顺概念树（概念名 ↔ 885xxx/886xxx 指数代码 ↔ 父概念）| 47 个概念（根 8 个）|
| `ths_index_constituents` | 指数成分（沪深300/创业板/深证成指/中证500/中证1000/北证50）| **2,454 只** |
| `ths_market_event` | 两市事件统计（涨停数/跌停数/成交额/事件类型）| 15 天 |

**脚本**：`scripts/ths_client_sync.py`
- `--mode daily`（约 **7~10s**，已挂 `scripts/derive_daily.bat` 每日 20:50）：
  人气榜 + 当日涨停/跌停/连板 + 龙虎榜名单 + 市场事件 + 概念树 + 指数成分
- `--mode full --days 30`（约 71s）：按 `trade_day` 回填最近 N 个交易日的连板/涨跌停历史
- 节流 0.6s/请求、3 次重试、日志 `data/logs/ths_client.log`

**登记**：`data_registry` 新增源 `ths_client`（实验性、非授权）+
5 个数据类型（`ths_popularity` / `ths_limit_history` / `ths_lhb_list` / `ths_concept` / `ths_index_constituents`）+
管线第 21 步 `ths_client`；数据页 `16 库 / 152 表 / 1.63 亿行` 可见。

**运行结果**：`derive_daily.bat` 全链路实测 **125s / exit 0**（含本步骤）。

⚠️ 再次提醒：这是**非公开、未授权**的客户端接口，随时可能失效；已按"研究用途"标注，
不进入生产依赖，也不得对外分发数据。若未来要稳定用，必须走同花顺官方授权接口。

## 附：接口清单文件

完整 540 条 URL 列表：`D:\小光工作区\05-临时文件\hexin_urls_10jqka.txt`（临时目录，未入库）。
如需长期维护，建议把筛选后的接口清单整理进本文件而不是临时目录。
