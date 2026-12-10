<p align="center">
  <h1 align="center">📈 stock-classroom</h1>
  <p align="center"><b>A股量化教室</b> — AI-LLM 驱动的 A 股交易策略研究 & 模拟交易系统</p>
</p>

<p align="center">
  <img src="https://img.shields.io/badge/version-v5.1-3fb950" alt="version">
  <img src="https://img.shields.io/badge/python-3.14-blue" alt="python">
  <img src="https://img.shields.io/badge/platform-Windows-0078D4" alt="platform">
  <img src="https://img.shields.io/badge/gui-Tauri2+Vue3-41CD52" alt="gui">
  <img src="https://img.shields.io/badge/license-MIT-8B949E" alt="license">
</p>

---

## ✨ 功能

| 模块 | 说明 |
|------|------|
| 🏠 **总览** | Landing 页: AI账户净值卡 / 最近最强策略 / 市场速览 / 主功能入口 / 账户中心 |
| 📊 **市场概览** | 三大指数实时行情 + 板块热度排行 |
| 🔍 **多因子选股** | 43因子 DSL 条件引擎，Top 20 推荐 + 一键模拟买入 |
| 💰 **模拟交易** | 账户/下单/撮合/持仓/T+1风控/费率 + 账户中心(改名/重置/删除) |
| 🤖 **AI 操盘手** | **长期自主 LLM 交易员（可多个）**: 每个交易员独立账户/模型/风格，每日自主读账户/持仓/行情/新闻并直接操作交易系统下单，形成长期记忆；总览页对比各交易员净值曲线与沪深300，可自定义新建/删除 |
| 🧠 **AI 对话操盘** | 16 工具 function calling，查行情→分析→下单，SSE 流式 |
| 🗂 **AI 自动操盘台** | 单标的闭环 / 组合重平衡 / 个股深挖 (SSE tool-calling 流式) |
| ♻ **策略进化闭环** | 5家族精确指标(α/年化/夏普)→LLM 提新契约→回测→裁决→模拟盘 |
| 📈 **K线图表** | TradingView Lightweight Charts 主图 + ECharts 回放器 |
| 📦 **持仓管理** | 纸面盘账本: 5策略收益曲线对比/每日持仓/每笔调仓 + 净值曲线 |
| 🔄 **数据管道** | **每日自动更新(Windows计划任务 17:00)**: K线池/基本面/纸面盘/净值快照 |
| 🛡 **卖出门三驱动** | **条件止损(8%)+移动止损(10%/15%激活)+策略卖出**, 无固定止盈, 保护优先于排名 |
| 🔬 **完整生命周期验证** | **verify_full_lifecycle**: 选股→买→持有(带保护)→卖→结算→净值逐日回放 |
| 🧪 **分周期测试** | **cycle_test**: 牛/熊/震荡/全周期分类 + 样本内/样本外(防过拟合) |
| 🔄 **周期策略轮换** | **判断器驱动**: 牛→B反转进攻 / 震荡→F价值Tilt / 熊→C低波动防守, 模拟盘自动切换 |
| 📊 **完整回测指标** | 日期区间+夏普+α/β/γ(信息比率)+收益率+交易频率+胜率+盈亏比+索提诺/Calmar/波动 |
| 📰 **事件驱动池** | AI账户当日涨停+热点板块, **isolated 突发利好·短期观察, 不进长期策略** |
| 🔎 **个股资讯深挖** | 选股剩前8只→豆包搜资讯→**LLM独立主观判断**(前置/后移/保持/剔名) |
| 🗄 **数据中心** | SQLite 多库浏览，表行数/列清单/日期范围 |
| ⚙ **设置中心** | 字体 + 窗口大小 + AI 供应商预设 + AI定时交易卡 |

## 🏗 架构 (v5.1 — 当前主线)

**Web 栈是唯一开发线**（浏览器开发体验）。PyQt5 旧版已于 2026-09-05 **归档移除**，`frontend/` 目录已不存在，后端也无任何 `frontend.*` 依赖。

```
Tauri Shell (web/src-tauri, frameless, 启动时拉起 stock-api.exe sidecar)
  └─ Vue3 SPA (web/src: views/router/stores/composables)
       └─ Flask API 127.0.0.1:5000 (backend/api/server.py, 18 blueprints, 统一 envelope)
```

- **前端信息架构 (v6)**: 6 个主页面 — 工作台 / 行情 / 策略 / 交易 / AI / 数据 + 设置；旧路由全部重定向。AI 页含「AI 操盘手 / 对话操盘 / 自动操盘台」三页签。
- **后端打包**: `package/stock_api.spec` → 单文件 `stock-api.exe` (PyInstaller, 含 akshare data)
- **前端打包**: `web/src-tauri` → NSIS/MSI 安装包 (bundle.resources 内嵌 stock-api.exe)
- **归档迁移**: 归档前已把 backend 依赖的纯逻辑迁到 backend：`frontend.plugins.research.worker` → **`backend/paper_worker.py`**，`frontend.plugins.trainer.engine` → **`backend/trainer_engine.py`**，`frontend/cyq_calculator.js` → **`backend/cyq_calculator.js`**。

## 🔄 核心交易循环

**全自动闭环**，含判断器驱动的周期轮换、三驱动卖出门、分周期验证。详见 **`docs/Trading_Loop.md`**。

```
数据引入(行情/基本面) → 多因子复合判断 → regime动态权重 → 周期策略轮换(判断器驱动)
  → 回测(分周期+样本外) → 模拟盘(多策略+轮动) → 每日复盘 → sell三驱动(止损/移动止损/策略卖出)
  → LLM介入(个股深挖+事件驱动) → 净值结算 → 迭代
```

- **卖出门三驱动**: 条件止损(8%) + 移动止损(10%/15%激活) + 策略卖出(排名调出), 无固定止盈(让利润奔跑)。
- **周期轮换**: 牛→B反转进攻 / 震荡→F价值Tilt / 熊→C低波动防守 — 模拟盘自动切换。
- **回测口径**: **日K线回测**(非Tick) — 每日以收盘价成交, 无盘中撮合/涨跌停校验(见 Trading_Loop.md §7-8)。

## 🚀 快速开始 (Web v5.0)

**一条命令起开发环境**（推荐；会先检查端口占用，避免和安装的桌面版抢 5000）：

```bash
python dev.py               # 后端 5000 + 前端 5173，Ctrl+C 一起停
python dev.py --kill        # 先停掉占用 5000 的桌面版后端再起
python dev.py --web-only    # 只起前端（后端已在别处跑）
```

安装的桌面版客户端常驻托盘并占用 5000，且它的后端是**冻结的旧构建**（改 Python 不生效），
所以开发时要么退出托盘里的应用，要么给开发环境换个端口：

```bash
# 后端换端口 + 前端代理跟着换（互不干扰）
python run_web.py --port 5001
cd web && SC_API_TARGET=http://127.0.0.1:5001 npm run dev
```

手动分步（等价于 dev.py 做的事）：

```bash
# 1) 后端 API (127.0.0.1:5000)
C:/Python314/python.exe run_web.py

# 2) 前端 dev (Vite HMR, 5173, 代理 /api → 5000，或 SC_API_TARGET)
cd web && npm run dev

# 3) 桌面壳 (可选, 需 Rust + VS BuildTools；debug 构建不会拉起 sidecar)
cd web/src-tauri && cargo tauri dev
```

> 桌面外壳（闪屏/托盘/单实例/系统通知）在浏览器里全是 no-op：`isTauri()` 为假时跳过，
> 因此浏览器开发体验与加桌面壳之前完全一致。

## 📦 打包 (Web)

```bat
rem 1) 后端 sidecar (PyInstaller, 含 akshare data)
python -m PyInstaller --clean --noconfirm package\stock_api.spec --distpath package\dist --workpath package\build_api
rem 2) 前端 + 外壳：一键脚本（内部 vcvars64 + npm build + 打包 nsis）
web\build_desktop.bat
rem 输出: web\src-tauri\target\release\bundle\nsis\股票教室_<版本>_x64-setup.exe
rem 安装：简体中文向导、当前用户安装、桌面/开始菜单快捷方式；卸载走控制面板或安装目录 uninstall.exe
```

## 💬 AI 助手配置

1. 启动后点击顶栏 ⚙ → **AI** 标签页
2. 填入 API Key (DeepSeek 等) → 测试连接 → 应用
3. 直接说"帮我买入100股平安银行"，AI 自动查价→下单

| 供应商 | 默认模型 |
|--------|---------|
| DeepSeek V4 | `deepseek-flash`（V4.1-Flash，支持思考模式/工具调用/图像，1M 上下文） / `deepseek-v4-pro`（V4-Pro-0813） |
| 智谱 GLM-4 | `glm-4-flash` |
| Kimi K2.6 | `kimi-k2.6` |

## 🎨 UI

暗色方案: `#0B0D11` (bg) / `#14171C` (panel) / `#D4A574` (accent gold) — graphite  
3 主题: graphite / obsidian / ivory

## 📄 文档

| 文档 | 内容 |
|------|------|
| [量化研究工作台路线图](docs/RESEARCH_WORKBENCH_PLAN.md) | 统一回测、实验追溯和 Agent 运行路线 |
| [Trading_Loop.md](docs/Trading_Loop.md) | **核心交易循环权威文档**（三驱动卖出门/回测口径/策略轮换） |
| [RESEARCH_AGENT.md](docs/RESEARCH_AGENT.md) | backend/agent 量化研究代理层：闭环架构/因子库/安全/验证 |
| [TASK_LOG.md](docs/TASK_LOG.md) | 量化研究里程碑：提交序列 + 验证状态 |
| 数据字典 | `docs/数据字典/` |

## 📜 许可

本项目以 **MIT License** 开源，详见 [LICENSE](LICENSE)。

## 🔐 安全

- 仓库**不包含**任何真实 API Key、密码、Cookie、账户凭据或行情数据库；
- 本地配置放 `backend/configs/settings.json`（已被 `.gitignore` 忽略），模板见 `backend/configs/settings.example.json`；
- 安全问题请按 [SECURITY.md](SECURITY.md) 私下报告，勿公开提交 Issue。

## 📦 数据与依赖

- 行情/财务/公告等 SQLite 数据位于 `data/`，**不随仓库分发**，需自行准备数据源；
- 数据接口依赖 AKShare / 同花顺 / 通达信等第三方服务，使用时请遵守各自的服务条款；
- 本项目仅用于研究与学习，不构成投资建议。

## 🛠 技术栈

| 层 | 技术 |
|----|------|
| 前端 | Tauri 2 + Vue3 + TypeScript + Lightweight Charts + ECharts + Pinia |
| 后端 | Flask (127.0.0.1:5000, 统一 envelope + jobman 线程池/SSE) |
| 数据库 | SQLite × 多库 (kline.db + fundamental.db + stock_cache.db + sim_trade.db + ai_trader.db + macro.db + agent.db) |
| 数据源 | AKShare / Sina API (三源回退 Sina主/TX/EM + 硬超时) |
| 模拟交易 | 自研 TradeEngine（市价/限价、T+1、佣金+印花税、净值快照） |
| 量化策略 | factor_engine + portfolio_rebalance (SelectionContract) + regime + sell_rules |
| LLM | openai SDK (DeepSeek 等)，对话操盘 16 工具 / AI 操盘手 13 工具 |
| 自动化 | update_daily.py（含第⑨步 AI 操盘手决策）+ Windows 计划任务 (项目 venv `.update-venv/`) |

## 📝 版本

| 版本 | 日期 | 要点 |
|------|------|------|
| v5.1 | 2026-09-09 | **AI 操盘手**（长期自主 LLM 交易员：专属账户 + 每日决策 + 长期记忆/自我风格，规则由交易系统强制）+ 前端 v6 信息架构（6 主页面 + 任务中心 + 设置记忆）+ PyQt5 残留清理归档 |
| v5.0 | 2026-08-31 | **Web 栈迁移**: Vue3+Vite+TS+ECharts+Tauri2 + Flask API v2 (blueprints+统一envelope+jobman SSE) + AI操盘台16工具 + 策略进化闭环 + AI定时自主交易 |
| v4.3 | 2026-08-27 | 总览 landing 页 / 策略进化闭环(α·年化·夏普精确指标) / 账户中心 / 净值曲线 / K线右栏抽屉 / 无边框自定义标题栏 / 每日自动更新(17:00计划任务) |
| v4.2.0 | 2026-07-27 | 模拟交易系统、AI Agent 工具调用、dp缩放、窗口大小设置 |
| v4.1.0 | 2026-07-24 | AI Agent 插件、设置面板重构、供应商预设 |
| v4.0 | 2026-07-23 | 插件化架构、伴侣面板、数据管道 |

---

<p align="center">
  <sub>develop by siyuan-chen & xiaoguang</sub>
</p>
