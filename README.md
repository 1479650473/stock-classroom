# stock-classroom · A 股量化教室

面向个人研究的 Windows 量化工作台。用浏览器或 Tauri 桌面壳查看 A 股行情、研究因子、运行策略回测、复盘模拟账户，并通过可选的 LLM 工具探索研究流程。

[MIT 许可证](LICENSE) · [快速开始](#快速开始) · [文档索引](docs/README.md) · [研究工作台路线图](docs/RESEARCH_WORKBENCH_PLAN.md)

| 模块 | 可以做什么 |
|---|---|
| 行情与数据 | 查看 K 线、市场概览、SQLite 数据资产、来源和更新状态 |
| 策略与回测 | 配置因子组合、调仓及退出规则，查看权益、回撤和交易明细 |
| Alpha 因子 | 本地因子研究、分层和组合验证；可读取另行生成的 Factor-GPT 产物 |
| 模拟交易 | 管理模拟账户、委托、持仓和净值，回顾交易过程 |
| AI 与研究任务 | 配置模型供应商，使用工具对话、策略研究和模拟交易员 |

当前仓库含多条回测路径，比较结果时请核对数据区间、候选池、成交及费用规则。统一实验登记、冻结输入和正式账户回测按[工作台路线图](docs/RESEARCH_WORKBENCH_PLAN.md)推进，[首版协议](docs/RESEARCH_WORKBENCH_P0.md)记录了执行规则与手算验收案例。

## 快速开始

以下命令面向 Windows PowerShell。准备 Git、Python 3.14 和 Node.js 22（建议 22.13 或更新的 22.x，含 npm）。浏览器开发模式只需 Python 和 Node.js。

在第一个终端克隆并启动 Flask：

```powershell
git clone https://github.com/1479650473/stock-classroom.git
Set-Location stock-classroom
py -3.14 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe run_web.py --port 5000
```

在第二个终端，从仓库根目录启动前端：

```powershell
Set-Location web
npm ci
npm run dev
```

打开 Vite 打印的地址，通常为 `http://localhost:5173`。API 默认在 `http://127.0.0.1:5000`，可访问 `/api/system/health` 检查连接。如果已安装的桌面版占用 5000，将后端端口改为 5001，并在第二个终端执行 `$env:SC_API_TARGET = 'http://127.0.0.1:5001'` 后重启 Vite。

### 数据与可选集成

空数据目录可用于连接检查。行情、回测和因子页需要相应的本地数据及工具产物。数据管道可按配置拉取或更新数据，来源和本机准备方式见[数据中心](docs/DATA_HUB.md)。

| 配置 | 用途 |
|---|---|
| `SC_DATA_DIR` | 指向本地 SQLite 数据目录，默认使用仓库根目录下的 `data/` |
| `STOCK_ML_HOME` | 指向可选的 stock-ml 工作区，供 Factor-GPT 产物展示使用 |
| `TRADING_AGENT_HOME` | 指向提供 `agent_env` 的交易环境工作区 |
| `SC_TRADE_DIR` | 指向可选的 Windows 券商客户端自动化工具目录 |

使用 AI 时，在软件设置中配置自己的模型供应商和密钥，先测试连接，再从行情查询或模拟账户开始。可参考[设置模板](backend/configs/settings.example.json)。本地设置、数据和账户文件应留在本机。客户端桥接只有在另行安装并配置工具后才可用。

### 开发检查与桌面构建

在 `web/` 运行 `npm run build` 做类型检查并生成前端构建。在仓库根目录运行 `python scripts/check_secrets.py` 检查跟踪文件中的常见凭据模式。构建 Windows 桌面安装包还需要 Rust、MSVC 构建工具、WebView2 以及用于 Flask sidecar 的 PyInstaller。构建入口见 [桌面构建脚本](web/build_desktop.bat)和 [PyInstaller 配置](package/stock_api.spec)，请先核对本机工具链和脚本路径。

## 项目结构

| 目录 | 职责 |
|---|---|
| `web/` | Vue、TypeScript、Vite 前端与 Tauri 桌面壳 |
| `backend/api/` | Flask API、任务提交和进度流 |
| `backend/strategy/`、`backend/alpha/` | 策略规则、回测、因子挖掘和分析 |
| `backend/trade_engine/`、`backend/trader/` | 模拟账户和 LLM 交易员 |
| `backend/agent/`、`backend/agent_runtime/` | Agent 工具、访问控制与运行组件 |
| `scripts/`、`docs/` | 工具脚本、架构、研究记录和开发说明 |

## 贡献与反馈

欢迎通过 Issues 报告问题或提出改进，附上提交版本、系统版本、复现步骤和脱敏输出。回测问题请同时说明研究入口、数据区间、股票池、基准与成交口径。安全问题请遵循 [SECURITY.md](SECURITY.md) 的私密报告流程。

## 许可与第三方声明

项目自有源码及文档采用 [MIT License](LICENSE)。可使用、修改、分发及商用，分发副本或实质部分时须保留版权和许可声明，软件按现状提供。

第三方依赖沿用各自的许可证和声明。[TradingView Lightweight Charts™](https://www.tradingview.com/) 按 Apache-2.0 授权，参见[上游署名声明](https://github.com/tradingview/lightweight-charts/blob/master/NOTICE)。分发构建产物时应保留随附依赖要求的许可与声明。

公开源码不附带行情数据库、模型权重或券商账户数据。数据和外部接口按各自授权及服务条款使用。项目用于研究与学习，不构成投资建议。

原 README 署名：siyuan-chen、xiaoguang。
