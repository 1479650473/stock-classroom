# TDX_SOURCE — 通达信数据源评估与实测（2026-10-30）

> 用户先后给了 4 个相关项目，结论如下：
> **行情/K线/分钟线在这些开源方案上都拿不到（实测全部空返回）；但「除权除息事件」和「财务快照」可用，
> 且它是独立第三方，正好用来校验我们的复权事件。**
> 合规上只采用 **MIT** 许可的 `injoyai/tdx`（Go 库）与 `tdxpy` / `mootdx`（PyPI，MIT）。

---

## 1. 四个项目对比

| 项目 | 星 | 许可 | 形态 | 实测结论 | 采用 |
|---|---|---|---|---|---|
| `adambbhe/TDX-finance-mcp-plugin-v3` | 43 | **MIT** | 通达信**云服务** MCP 客户端（需 `TDX_API_KEY`）| 代码干净（index.js 8,327 行可读、0 eval、仅 2 个通达信域名）；但**要 token**，我们没申请 | 备选（有 token 可用）|
| `Neoooo0909/tdx-mcp` | 40 | **无 LICENSE** | 纯 Python TDX 协议实现 | 无许可 + 2026-07 后停更 + parser 只有 quote | ❌ 不采用 |
| `oficcejo/tdx-api` | 953 | **无 LICENSE** | Go 本地服务 + Docker + 32 API | 功能最全（10 种周期 K 线），但仓库**没有 LICENSE 文件**（README 声称 MIT）| ❌ 不采用（法律风险）|
| **`injoyai/tdx`** | 787 | **MIT** ✓ | Go 协议库（上游）| 功能最全、活跃（2026-10-26 推送）、有 `docs/gbbq_除权除息与复权算法.md` | ✅ **参考/可用** |
| **`tdxpy` / `mootdx`**（PyPI）| — | **MIT** ✓ | 纯 Python TDX 协议 | 装进独立 venv，实测可用（见 §2）| ✅ **采用了** |

> `oficcejo/tdx-api` 就是基于 `injoyai/tdx` 的封装。既然上游是 MIT，正确做法是**用上游**，
> 而不是用没有许可的封装层。

## 2. 实测：哪些通、哪些不通

独立 venv：`.tdx-venv`（Python 3.13，`uv pip install tdxpy mootdx`），**不污染生产环境**。

| 能力 | 方法 | 结果 |
|---|---|---|
| 服务器连通 | TCP 7709 | ✅ 5 个服务器可连（124.71.187.122 / 180.153.18.170 / 115.238.56.198 / 122.51.120.217 / 60.191.117.167 等）|
| 代码表 | `get_security_list(1, 0)` | ✅ 返回（上证指数 999999 等）|
| **除权除息** | `get_xdxr_info(market, code)` | ✅ **可用**，含 category=1(除权除息) / 5(股本变化) |
| **财务快照** | `get_finance_info(market, code)` | ✅ 可用（37 字段：流通股本/行业/上市日/总资产/主营收入…）|
| **日线/分钟线** | `get_security_bars` / `get_index_bars` | ❌ **全部返回 None**（15 个服务器、10 种周期、多种参数全试）|

```text
124.71.187.122:7709  connect=0.15s  quotes=0  bars10=0
180.153.18.170:7709  connect=0.16s  quotes=0  bars10=0
115.238.56.198:7709  connect=0.15s  quotes=0  bars10=0
（共 12 个服务器，全部 bars/quotes = 0；但 list/xdxr/finance 都有数据）
```

**判断**：这些公共服务器**只开放静态数据**（代码表、股本变迁、财务快照），
行情类命令被关闭或协议版本不匹配。所以 **TDX 方案补不了我们的分钟线缺口**。

## 3. 已落地：TDX 作为「第三方复权事件源」

`scripts/tdx_pull_events.py` → 新表 `adj_event_tdx`

| 项 | 结果 |
|---|---|
| 覆盖 | **5,124 只 / 56,525 条**除权除息事件（452 只为空=上市后还没分红）|
| 耗时 | 69 秒（4 线程）|
| 单位换算 | TDX 的 `fenhong` 是**元/10股** → ÷10 变成每股，与 hithink `adj_event` 对齐 |
| 交叉验证 | 600519 茅台 2025-06-26：TDX `fenhong=276.73 元/10股` = **27.673 元/股**，与 hithink `dividend_per_share=27.673` **完全一致** ✓ |

### 事件仲裁结果（`scripts/qfq_arbitrate.py`）

对每只票用 4 套事件（hithink / tdx / 并集 / 交集）各算一遍 qfq，取 p95 最小者：

| 事件集 | 胜出 |
|---|---|
| **hithink** | **5,477** |
| tdx | 29 |

- 只有 **27 只（0.5%）** 因换事件源而改善 → **同花顺事件质量已经很高**，通达信的价值在"交叉验证"。
- 典型差异：`000564` 同花顺缺 `20170717/20180713/20211231`；`600734` 同花顺多 `20220215`。
- 结果写入 `adj_event_best`（57,687 行 / 5,506 只）。

## 4. 安全审计摘要

| 项 | 结果 |
|---|---|
| `mootdx` / `tdxpy`（PyPI）| **MIT** ✓；纯 Python，无二进制；安装在独立 venv |
| `injoyai/tdx` | **MIT** ✓；Go 源码可自审；2026-10-26 仍更新；含复权算法文档（质量很高，见 `docs/ADJUST.md`）|
| `oficcejo/tdx-api` | **无 LICENSE** ❌ → 不引入（Dockerfile 干净、代码可读，但许可缺失无法合规使用）|
| `Neoooo0909/tdx-mcp` | **无 LICENSE** ❌ + 停更 |
| `TDX-finance-mcp-plugin-v3` | MIT ✓、index.js 无混淆无外联；但需通达信云服务 token |

## 5. 结论

1. **TDX 路线对"分钟线"无效** —— 公共服务器不给行情。分钟线仍只能走 baostock（1,211 只）
   或 CNEquity（需自建 TDX 客户端，但同样受服务器限制）。
2. **TDX 路线对"复权事件"有效** —— 已是我们的**第三方事件源**，并促成了主库 qfq 质量审计
   （见 `docs/ADJUST.md` §5：用复算抓出 60 只票、1.4 万行明显错误的 qfq）。
3. 若后续想要通达信官方云能力（分钟K、F10 73 条路由、涨跌停价），需要申请
   `TDX_API_KEY`，届时可用 `adambbhe/TDX-finance-mcp-plugin-v3`（MIT）。
