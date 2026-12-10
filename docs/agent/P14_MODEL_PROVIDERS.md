# P14：模型接入专业化 —— 厂商适配 / API Key / 余额用量 / 账户彻底隔离

- 日期：2026-11-05
- 用户要求：DSH 引擎拆出来后**不再用 DeepSeek 官方账户登录**，彻底去除账户痕迹，全部走 API Key；
  在**设置页**可调整；对厂商做专业适配（可用模型、用量、余额等），参考 DeepSeek 官方 API 文档。
- 关键纠偏：模型接入改造只作用于**项目运行时自己的 home**；桌面发行版 DSH 的
  `~/.dsh/.credentials.yaml` 属于用户环境，**只读、绝不修改**（详见 §5）。

---

## 1. DeepSeek 官方 API 实测（2026-11-05）

| 接口 | 结果 |
|---|---|
| `GET https://api.deepseek.com/models`（Bearer） | 200；`deepseek-flash`、`deepseek-v4-pro`；含 `name/context_window/max_output_tokens/input_modalities/output_modalities/effort` 等元数据 |
| `GET https://api.deepseek.com/user/balance`（Bearer） | 200；`is_available`、`balance_infos[{currency,total_balance,granted_balance,topped_up_balance}]`（实测 CNY 4.94） |
| Base URL | OpenAI 兼容 `https://api.deepseek.com`；Anthropic 兼容 `https://api.deepseek.com/anthropic` |
| 错误 | 401 鉴权失败（不回显上游原文/密钥） |

## 2. 厂商适配层（新 `backend/agent_runtime/provider_adapters.py`）

- `Vendor`：`deepseek / openai / anthropic / openai-compatible / custom`，带 baseURL 预设与协议；
- 能力矩阵（`capabilities`）：`models`、`balance`、`usage`；
- `fetch_models`：按厂商调 `/models` 并归一化（DeepSeek 完整元数据；OpenAI/Anthropic 标准字段）；
- `fetch_balance`：DeepSeek `/user/balance`（取 baseURL 的 origin，兼容 `/v1`、`/anthropic` 子路径）；
- `diagnose`：模型/余额分步耗时 + 安全错误码（`auth / rate_limited / timeout / network / http_error / invalid_response / unsupported`）；
- 安全：key 只在内存/请求头；不打印、不落日志；响应体上限与超时；错误不回显上游正文。

## 3. 配置与 API

- provider schema 增加 `vendor`、模型元数据（contextWindow/maxOutputTokens/input/output modalities/effortLevels/ownedBy）、
  `capabilities`；内置 provider 改名 **`deepseek-api`（显示「DeepSeek API」）**，旧的 `deepseek-official` 自动迁移。
- **引擎 id 映射**：DSH 内置 provider 路由 id 硬编码为 `deepseek-official`；写 profile patch 的默认模型时
  将 `deepseek-api` 映射为 `deepseek-official`，避免运行时找不到路由（已真实验证调用成功）。
- 新增端点（桌面通道 + 本机回环，no-store）：
  - `POST /api/agent_runtime/models/sync` `{providerId}` → 实时模型目录（+延迟/能力）；
  - `GET /api/agent_runtime/models/balance?providerId=` → 实时余额；不支持 → 400 `balance_unsupported`；
  - `POST /api/agent_runtime/models/diagnostics` `{providerId}` → 模型/余额分步诊断；
  - `GET /api/agent_runtime/models/usage?scope=supervisor|company` → 本机 DSH 会话用量（按 provider/model 聚合）；
  - `GET /models` 增强：vendor/capabilities/模型元数据/hasKey（**永不返回 apiKey**）。

## 4. 设置页（唯一编辑入口）

- 「设置 → 模型接入（API）」：厂商卡片（DeepSeek API / OpenAI / Anthropic / OpenAI 兼容 / 自定义）、
  能力标签（模型/余额/用量）、同步模型、测试连接、查看余额、查看用量、编辑、设为默认、添加厂商、
  运行默认模型选择、应用并重启；
- 顶部明确声明：**仅 API Key 接入，不使用账户登录/OAuth/授权回调，没有账号概念；API Key 只提交本机后端，
  不回显、不写入浏览器存储、不进入日志**；
- AI 控制台保留摘要与「在设置中管理」入口，不再有第二套编辑逻辑。

## 5. 账户痕迹彻底隔离（含纠偏）

- 项目运行时默认凭据文件改为 `<运行时 home>/.credentials.yaml`（与桌面 `~/.dsh` 完全隔离）；
  - 首次启动只**只读**从 `~/.dsh` 复制 `DEEPSEEK_API_KEY` 到项目 home；
  - 复制内容**只有 version/refs**，不含账户授权记录；
  - **绝不写、不删、不改**用户桌面的 `~/.dsh`（代码强制守卫 + 测试）。
- 项目 home 内残留的账户记录（若有）会在启动时幂等清理（`credential_cleanup.py`）；
- 引擎账户插件（`deepseek-account` / `llm-deepseek-account` / `account-controller`）在 profile patch 中
  `disabled: true`：DSH base bundle 定义了这些插件，patch 只能禁用不能删除；产品层面从不加载/登录/使用。
- 内置 provider 命名与显示改为「DeepSeek API」，不再出现"官方账号/登录"语义。

## 6. 验证

| 项 | 结果 |
|---|---|
| 实时同步模型 | 200；2 个模型（deepseek-flash / deepseek-v4-pro）含上下文/输出/模态/effort |
| 实时余额 | 200；CNY 4.94（实测） |
| 诊断 | 200；`ok=true`，models 144ms / balance 400ms 左右 |
| 本机用量 | 200；按 provider/model 聚合（historical `deepseek-official/deepseek-flash` 157 calls） |
| 默认模型切换 | `deepseek-api/deepseek-flash`；patch 写入 `provider: deepseek-official`（引擎路由） |
| **真实模型调用** | 主管回复「4」（2+2）→ API Key 路线可用 |
| 设置页 UI | 模型接入面板渲染：厂商卡片、能力标签、同步/余额/用量/诊断/默认 |
| 凭据隔离 | 桌面 `~/.dsh` 账户记录保留；项目 `dsh_home/.credentials.yaml` 只有 API Key、无账户记录 |
| 测试 | provider_adapters 33 / model_config 70 / agent_runtime 187 / provider_api 28 / blueprint 34 全绿；前端 build 0 错误 |

## 7. 边界 / 下一轮

1. 余额仅 DeepSeek 官方支持（OpenAI/Anthropic 无公开接口 → 显示 unsupported）；
2. 用量是**本机 DSH 会话统计**（不用于计费）：company 范围最多最近 50 个会话、约 10s 预算、30s 缓存；
3. 账户插件仍在引擎 base bundle 中，以 disabled 方式隔离；若要求"文件层面零账户条目"，需后续做自定义 bundle 副本；
4. `deepseek-flash` 支持图片输入，但当前离线模型默认仅文本；图片模型支持留待后续；
5. 生产打包（安装版）还未包含本轮的 provider 适配器/设置面板，需要打包轮同步。
