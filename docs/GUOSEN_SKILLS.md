# 国信证券 AI Skills 接口评估（2026-11-06）

## 这是什么

用户提供的 6 个 zip 是**国信证券「小信智慧助手」官方 skill 包**（`SKILL.md` + `scripts/get_data.py`），
底层服务：`https://dgzt.guosen.com.cn/skills`。

- 鉴权：**API Key**，两种环境变量名：
  - `GS_API_KEY`（行情 / 财务 / 宏观）
  - `COZE_GUOSEN_API_KEY_<skill_id>`（ETF 筛选 `7627056463827140634`、基金对比 `7627085587157205043`）
- API Key 已存**仓库外**：`D:\小光工作区\shared_workspace\tools\.guosen_skills_key`（严禁入库/打印/写日志）
- 来源为用户提供；使用前应自行确认**授权范围、有效期、是否可重置/吊销、配额**

## 实测能力（2026-11-06，全部用用户 key 实测通过）

| Skill | 能力 | 返回结构 | 实测样例 |
|---|---|---|---|
| `gs-stock-market-query` | 实时行情（A股/北交所/港股/美股）、近 N 日历史+MA、资金流（1~60日）、涨跌幅排名、相关证券 | **JSON** | 600519 盘中 1449.03；00700 港股实时；AAPL 美股实时；past_hq 10 日 + MA5/MA10；fund_flow 5 日；multi_hq 涨幅榜（含北交所 920085 +148.74%）|
| `gs-stock-financial-query` | A股/港股 财务三表（利润/资产负债/现金流）| **JSON**（字段极全，含同比）| 600519 2025 年报利润表成功（注意 `--market` 必须 `SH`/`SZ`，传 `1` 会返回空）|
| `gs-economy-query` | 宏观经济 NL 查询（GDP/CPI/PPI/利率/汇率…）| **Markdown 答案**（AI 生成 + 脚注）| 「中国2026年三季度GDP」→ 同比 4.5%、分产业/结构/压力段 |
| `gs-smart-stock-picking` | 条件选股（财务+技术指标）| **文本列式**（股票代码/简称/行业 + 指标列表）| 「市盈率<15 的银行股按 ROE 排序」→ 42 家，含 601169.SH 等代码 |
| `gs-fund-compare` | 场外基金 2~4 只对比（业绩/风险/资产配置/经理）| **Excel + txt** | 000001 vs 110022 → 华夏成长 vs 易方达消费，10.4KB Excel |
| `gs-etf-filter` | ETF 专业榜单 / 自定义多维筛选 | **Excel + txt** | 高分红低波动榜 → 4 只 ETF，19 列（规模/股息率/近60日涨幅/实时涨跌…）|

## 限制与注意

- `market`：单次实体数有上限（SKILL.md 表格未逐项确认）；`wantNum ≤ 80`、`period ≤ 60`
- `fund-compare`：2~4 只基金；`etf-filter`：最多 100 只
- **无公开配额/SLA 文档**，频率未知 → 只能低频谨慎调用
- 输出格式不统一：JSON（行情/财务）、Markdown（宏观）、文本（选股）、Excel（基金/ETF）
- 依赖：`httpx/pandas/openpyxl`（生产 venv 已具备）；`matplotlib` 缺失但基金对比仍能出 Excel
- 宏观是 **AI 生成的 markdown**（有脚注但不可审计）→ 不落库，仅人工参考

## 与现有数据栈对比

| 能力 | 我们现在 | 国信增量 |
|---|---|---|
| A股实时行情 | 盘中用东财/新浪，不落库 | 可作备选/交叉校验 |
| **港股/美股行情** | **完全没有** | ⭐ 实时 + 近 N 日历史 + 资金流（最大增量）|
| A股财务三表 | 同花顺 2016Q4 起 | 冗余（可校验）|
| **港股财务三表** | **没有** | ⭐ 增量 |
| 宏观 | `macro.db` 10 条序列（cn10y/us10y…）| NL 答案不可审计 → 仅参考 |
| 选股 | 自有因子体系 | 快速条件筛选辅助 |
| **基金对比 / ETF 筛选** | **没有** | ⭐ 增量（报告式）|

## 建议

1. **优先接**：港股/美股行情（实时 + 近 N 日）→ 新库或扩展行情表；港股财务三表
2. 基金对比 / ETF 筛选：按需生成 Excel 报告，**不进日常管线**
3. 宏观 NL：不落库（不可审计，仅人工参考）
4. 合规：这是**官方 skill 服务**（与同花顺客户端逆向不同），但仍以账号授权范围为准；
   key 不硬编码、不入库、不打印；建议向国信确认配额与有效期
5. 安全：key 已存仓库外文件；如泄露到 guosen 页面重置

## 已接入：港股/美股行情（2026-11-06）

优先把**港股/美股行情**接进来（我们此前完全没有海外行情）：

- **库**：`data/hk_us.db`
  - `hk_us_meta`：试点清单 10 只（5 港股 + 5 美股）
  - `hk_us_quote`：实时快照（按 code+交易日，盘中多次运行覆盖为最新）
  - `hk_us_daily`：**500 日日K**（含 MA5/MA10，首次回填 5,000 行 / 10 只）
- **脚本**：`scripts/hk_us_sync.py`
  - `--mode daily`（约 **11s**，已挂 `derive_daily.bat` 20:50）：1 次批量快照 + 逐只近 30 日历史
  - `--mode full --days 500`（约 13s）：回填 500 日
- **试点清单**：港股 腾讯 00700 / 阿里 09988 / 美团 03690 / 建行 00939 / 小米 01810；
  美股 AAPL / MSFT / NVDA / TSLA / GOOGL
- **登记**：新分类「海外」+ 数据类型 `hk_us_quote`/`hk_us_daily` + 管线第 22 步 `hk_us`；
  数据页 **17 库 / 155 表 / 1.6385 亿行** 可见
- **实测**：`derive_daily.bat` 全链路 `exit=0 / 158s`；快照 10 只、日K 5,000 行

### ⚠️ TLS 安全提示（必须知悉）
国信这个服务端 TLS 配置过旧：要求 **legacy renegotiation + 弱 cipher**，任何客户端都必须
`check_hostname=False + CERT_NONE + OP_LEGACY_SERVER_CONNECT + set_ciphers('ALL:@SECLEVEL=0')`
才能连通（官方自己的脚本也是这么绕的）。这意味着 **key 与行情走的是无法验证服务器身份的通道**：
- 仅在可信网络使用；
- 已把 key 放在仓库外文件、代码不打印；
- 建议向国信反馈升级 TLS 配置。

## 复现（key 从仓库外文件读取）

```powershell
$env:GS_API_KEY = Get-Content 'D:\小光工作区\shared_workspace\tools\.guosen_skills_key' -Raw
$py = 'D:\小光工作区\projects\stock-classroom\.update-venv\Scripts\python.exe'
$base = Join-Path $env:TEMP 'guosen_skills'

# 行情：单只 / 历史 / 资金流 / 涨幅榜
& $py "$base\gs-stock-market-query\gs-stock-market-query\scripts\get_data.py" single_hq --code 600519 --set_code 1
& $py "$base\gs-stock-market-query\gs-stock-market-query\scripts\get_data.py" past_hq --code 600519 --set_code 1 --want_nums 10 --mas 5,10
& $py "$base\gs-stock-market-query\gs-stock-market-query\scripts\get_data.py" fund_flow --code 600519 --set_code 1 --period 5
& $py "$base\gs-stock-market-query\gs-stock-market-query\scripts\get_data.py" multi_hq --set_domain 6 --want_num 5

# 财务（market 用 SH/SZ）
& $py "$base\gs-stock-financial-query\gs-stock-financial-query\scripts\get_data.py" a_income --code 600519 --market SH --report_type Q4 --count 2

# 宏观 NL
& $py "$base\gs-economy-query\gs-economy-query\scripts\get_data.py" '中国2026年三季度GDP'
```
