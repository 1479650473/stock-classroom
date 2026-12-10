# P5 封装：5.4.0 Tauri 接线 + 发布脚本（安装版 / 便携版共存）

- 日期：2026-11-04
- 范围：封装（打包）链路。只动 `web/src-tauri/{tauri.conf.json,Cargo.toml,src/lib.rs}`、
  `web/package.json`（+ lock 里的版本字段）、`pyproject.toml`、`backend/api/server.py`（仅版本字符串）、
  新增 `scripts/build_release.py` 与本文件、`.gitignore` 加 `release/`。
  **不动** `package/stock_api.spec`、`package/dist/**`（并行 agent 在重建 sidecar）、
  `backend/company/**`、`backend/agent_runtime/**`、`web/src/**`。
- 结论：版本统一到 **5.4.0**；`spawn_backend` 补齐「数据根 + 便携 agent 运行时探测」；
  `scripts/build_release.py` 可一条命令产出 `release/股票教室-5.4.0/` 便携目录（可选 NSIS 安装器）；
  `cargo check` 通过（exit 0）。**完整 release 构建留给 Lead 跑**（本交付未跑，避免与并行 sidecar 构建抢资源）。

---

## 1. 目标与两种形态

一个代码库要同时给出两种可交付形态，且**都不影响开发版**：

| 形态 | 产物 | 适用 | 数据位置 | 升级方式 |
| --- | --- | --- | --- | --- |
| **安装版（NSIS）** | `股票教室_5.4.0_x64-setup.exe`（约 117 MB） | 普通用户，双击安装、开始菜单/桌面快捷方式 | `<安装目录>\data\`（默认 `%LOCALAPPDATA%\股票教室\data`） | 覆盖安装同 identifier 的新安装器 |
| **便携版（免安装目录）** | `release\股票教室-5.4.0\`（145.8 MB；带运行时约 935 MB） | 绿色版、拷 U 盘、多版本并存、给同事试 | `<解压目录>\data\` | 解压新目录 + 拷回 `data/` |

共同点：

- 主程序 `StockClassroom.exe` = Tauri v2 壳，前端已内嵌（`frontendDist: ../dist`），**没有外部前端文件**；
- 后端是独立进程 `stock-api.exe`（PyInstaller onefile，Flask，`127.0.0.1:5000`），由壳在 release 构建下自动拉起；
- 只监听回环地址；托盘常驻、单实例（再次双击只唤起已有窗口）；
- 公司 AI（dsh 运行时，`127.0.0.1:3082`）走「便携运行时优先」的四级启动优先级（见 §5）。

与开发版共存：

- 磁盘上可以同时存在安装版、便携版、仓库开发版，互不覆盖（数据目录各自独立）。
- **同一时刻只建议一个后端占 5000**。壳启动时会先探测 `127.0.0.1:5000`，已有实例则直接复用、不重复拉起
  （`web/src-tauri/src/lib.rs` 的端口探测段）。
- 安装版与便携版共用 bundle identifier `com.stockclassroom.app`，**单实例锁也是同一个**：
  先启动哪个，后启动的那个只会唤起它。要并行跑两套，只能改 identifier 重新构建。
- 开发版（`cargo tauri dev` / `python run_web.py`）完全不读发布目录，也不受本封装影响（见 §7）。

---

## 2. 构建命令

### 2.1 一步式（推荐，`scripts/build_release.py`，纯标准库）

```powershell
cd "D:\小光工作区\projects\stock-classroom"

# 正式发布：sidecar → 前端 → Tauri(+NSIS) → 组装便携目录，并随包携带 789MB agent 运行时
C:\Python314\python.exe scripts\build_release.py --version 5.4.0 --bundle --with-agent-runtime

# 只组装已有产物（不跑重型步骤；产物在就直接成包，缺产物报错退出）
C:\Python314\python.exe scripts\build_release.py --version 5.4.0 --skip-sidecar --skip-frontend --skip-tauri

# 只看计划，不执行、不写盘
C:\Python314\python.exe scripts\build_release.py --version 5.4.0 --dry-run
```

| 参数 | 含义 |
| --- | --- |
| `--version` | 发布版本号；缺省读 `web/src-tauri/tauri.conf.json`。与 conf 不一致会**直接报错**（避免安装器名字与程序版本打架） |
| `--skip-sidecar` | 跳过 `python -m PyInstaller package/stock_api.spec --noconfirm --clean` |
| `--skip-frontend` | 跳过 `npm run build`（cwd=`web`） |
| `--skip-tauri` | 跳过 `cargo tauri build`（cwd=`web/src-tauri`） |
| `--bundle` | `cargo tauri build` 产出 NSIS 安装器，并把安装器归档到 `release/`；不加则 `--no-bundle` 只出 exe |
| `--with-agent-runtime` | 把便携 dsh 运行时复制进发布目录（约 789 MB / 6.2 万文件） |
| `--agent-runtime-from` | 指定运行时来源目录（缺省 `build/agent-runtime`） |
| `--full` | 便捷开关，等价 `--bundle --with-agent-runtime`（重型步骤仍由 `--skip-*` 控制） |
| `--dry-run` | 打印计划与将要执行的命令，不执行 |

退出码：`0` 成功 / `1` 失败（`[FAIL] ...`）/ `2` 参数错误。
脚本只写 `release/`、`web/dist/`（npm 写）、`web/src-tauri/target/`（cargo 写）；
不碰 `node_modules`，不启停 5000 / 5173 / 3082。

### 2.2 手工分步（等价，排障时用）

```powershell
cd "D:\小光工作区\projects\stock-classroom"

# ① sidecar（产物必须落在 package/dist/stock-api.exe）
C:\Python314\python.exe -m PyInstaller package\stock_api.spec --noconfirm --clean

# ② 前端（web/dist，随后由 Tauri 内嵌）
cd web; npm run build; cd ..

# ③ 主程序 + 安装器
cd web\src-tauri
cargo tauri build                    # 带 NSIS（bundle.targets=["nsis"]）
# cargo tauri build --no-bundle      # 只出 exe

# ④ 组装（或直接跑脚本的 --skip-* 模式）
C:\Python314\python.exe scripts\build_release.py --version 5.4.0 `
    --skip-sidecar --skip-frontend --skip-tauri --bundle --with-agent-runtime
```

要求（本机已满足）：Windows x64、Python 3.14（`C:\Python314\python.exe`）、Node 24（v24.21.0）、
`cargo` 1.97 + `cargo-tauri` 2.10.1（`cargo tauri ...`）。

---

## 3. 目录布局：安装版 vs 便携版

### 3.1 文件放置表

| 内容 | 安装版（NSIS，`installMode: currentUser`） | 便携版（`release/股票教室-5.4.0/`） | 谁放的 |
| --- | --- | --- | --- |
| `StockClassroom.exe` | `<安装目录>\StockClassroom.exe`（Tauri 主程序，`mainBinaryName`） | `<解压目录>\StockClassroom.exe` | Tauri 构建 / 脚本复制 |
| `stock-api.exe` | `<安装目录>\stock-api.exe`（`bundle.resources` 映射到根，与 exe 同层） | `<解压目录>\stock-api.exe` | Tauri 打包 / 脚本从 `package/dist` 复制 |
| `backend\configs\settings.example.json` | `<安装目录>\backend\configs\settings.example.json` | **不带**（见 §10 第 3 条；后端 `save_settings` 会自建 `backend\configs`） | Tauri 打包 / 无 |
| `agent-runtime\`（789 MB） | 当前**不随安装包**；如需：加一条 resources 映射 → `<安装目录>\agent-runtime\` | `<解压目录>\agent-runtime\`（仅 `--with-agent-runtime`） | 脚本复制 `build/agent-runtime` |
| 前端（`web/dist`） | **内嵌在 `StockClassroom.exe` 里**（`frontendDist: "../dist"`） | 同左，无外部文件 | Tauri 构建 |
| `data\` | `<安装目录>\data\`（运行期创建/写入；安装目录对当前用户可写） | `<解压目录>\data\`（脚本先建空目录） | 壳传入 `SC_DATA_DIR`，后端建库 |
| `VERSION.json` | 无（版本看安装器/程序属性） | 有：version / build_at / sha256 / 体积 / 警告 | 脚本生成 |
| `README_使用说明.md` | 无 | 有（中文：解压即用/数据/公司 AI/开发版/未签名） | 脚本生成 |
| NSIS 安装器 | — | 归档到 `release\股票教室_5.4.0_x64-setup.exe`（与版本目录同级） | 脚本 `--bundle` |

> 安装版路径说明：Tauri v2 在 Windows 上 `resource_dir()` 就是**安装目录**（没有单独的 `resources/` 子层），
> 所以 `stock-api.exe` 落在安装目录根、和主程序同层。壳的探测顺序也兼容历史的
> `<资源目录>\stock-api\stock-api.exe` 子目录布局，两种都能找到。

### 3.2 便携版目录树（`--bundle --with-agent-runtime` 完整形态）

```
release\
├─ 股票教室_5.4.0_x64-setup.exe        （安装版交付物；体积取决于 sidecar，5.3.0 期实测 116.6 MB）
└─ 股票教室-5.4.0\                     ≈935 MB（145.8 MB 基础 + 789.4 MB 运行时）
   ├─ StockClassroom.exe               3.9 MB   ← 主程序（内嵌前端）
   ├─ stock-api.exe                    141.8 MB ← Flask sidecar（2026-11-04 重建后体积）
   ├─ agent-runtime\                   789.4 MB / 62,543 文件
   │  ├─ node.exe                      89.2 MB  v24.21.0
   │  ├─ dsh\lib\bin.js                11.8 KB  dsh 0.2.1-rc.5 入口
   │  ├─ dsh\node_modules\             700 MB（dsh 整包依赖）
   │  └─ VERSION.json                  dsh/node 版本与构建来源
   ├─ data\                            （空目录，运行期写库）
   ├─ VERSION.json                     sha256 与体积清单（也记 warnings）
   └─ README_使用说明.md                解压即用说明
```

组装用**硬链接优先**（`os.link`，同盘秒级）跨盘/失败自动回退 `shutil.copy2`；
复制后核对「文件数 + 总字节」与源一致，不一致直接失败（不留半成品）。

---

## 4. 环境变量表（壳注入后端子进程）

全部在 `web/src-tauri/src/lib.rs::spawn_backend` 里注入（**仅 release 构建**；debug 构建该函数是 no-op）。
数据根 `<DATA>` = 桌面偏好 `data_dir`（非空时）→ 否则 `<StockClassroom.exe 同目录>\data`。

| 变量 | 值 | 读取方 | 作用 |
| --- | --- | --- | --- |
| `SC_DATA_DIR` | `<DATA>` | `backend/api/paths.py`、`backend/data_manager.py` | 行情/财务/公告/模拟盘等主库目录；**显式注入**以避免 sidecar 在子目录时数据分裂 |
| `SC_COMPANY_DB` | `<DATA>\company.db` | `backend/company/db.py` | 公司库（资金簿/持仓/任务/结论/告警） |
| `SC_COMPANY_INBOX` | `<DATA>\company_inbox` | `backend/company/**` | 7 个 inbox Source + `replies.jsonl` |
| `SC_COMPANY_AUTO_INIT` | `1` | `backend/api/server.py` 启动段 | 进程启动时 `ensure_company()`（幂等，建三资金簿） |
| `SC_COMPANY_FIRST_RUN` | `1` | `backend/company/first_run.py` | 首启写 DSH 公司宪章 / inbox 配置（daemon 线程） |
| `SC_COMPANY_SCHEDULER` | `1` | `backend/company/scheduler.py` | 调度线程（复利再平衡等） |
| `SC_AGENT_RUNTIME_AUTO_START` | `1` | `backend/agent_runtime/watchdog.py` | 后端起来后自动拉起 dsh 运行时 |
| `SC_AGENT_RUNTIME_WATCHDOG` | `1` | 同上 | 看门狗（崩溃/退出自愈，手动停止标记生效） |
| `SC_AGENT_RUNTIME_HOME` | `<DATA>\agent-runtime` | `backend/agent_runtime/config.py` | 运行时状态根（`dsh_home/`、`state/`、`backups/`、`upgrades.jsonl`） |
| `SC_AGENT_RUNTIME_PORTABLE_DIR` | `<检测到的运行时根>` | `config.py::portable_runtime_dir` | **仅当** `node.exe` 与 `dsh/lib/bin.js` 同时存在才注入；否则不设，回退全局 dsh |

未注入、留给开发/排障手工设置（默认值见 `backend/agent_runtime/config.py`）：

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `SC_AGENT_RUNTIME_LAUNCHER` | 空 | 显式启动命令（JSON 数组或带引号命令），优先级最高，压过便携运行时 |
| `SC_AGENT_RUNTIME_DSH_BIN` | `%APPDATA%\npm\node_modules\@deepseek-ai\dsh\lib\bin.js` | 全局 dsh 入口（第 3 优先级） |
| `SC_AGENT_RUNTIME_PROFILE` / `_HOST` / `_PORT` | `quant-company` / `127.0.0.1` / `3082` | 运行时 profile 与监听地址 |
| `SC_AGENT_RUNTIME_BUNDLE` | 空 | 领域 bundle（如 `dsh-superagent`）安装来源 |
| `SC_AGENT_RUNTIME_MCP_COMMAND` / `_CWD` / `_MCP_DISABLE` | 空 | MCP 桥接（默认关闭） |
| `SC_AGENT_RUNTIME_WATCHDOG_INTERVAL` / `_FAILURES` / `_MAX_RESTARTS` / `_GRACE` | 见 config.py | 看门狗节奏与重启上限 |

端口：后端固定 `--port 5000`（壳传入）；运行时默认 `127.0.0.1:3082`。
后端日志：`%LOCALAPPDATA%\com.stockclassroom.app\logs\stock-api.log`（壳重定向 stdout/stderr）。

探测定序（`lib.rs`）：

1. `<sidecar 所在目录>\agent-runtime`（安装版 = `<安装目录>\agent-runtime`）；
2. `<StockClassroom.exe 同目录>\agent-runtime`（便携版；与 1 相同则去重）；
3. 两个文件都 `is_file()` 才算命中 → `SC_AGENT_RUNTIME_PORTABLE_DIR`；否则打印「回退全局 dsh」并继续启动。

---

## 5. agent-runtime：789 MB 的取舍与获取

**是什么**：把 `node.exe`（v24.21.0，89.2 MB）+ npm 全局 `@deepseek-ai/dsh` 整包（700 MB / 62,541 文件）
平铺成 `<运行时根>/node.exe` + `<运行时根>/dsh/lib/bin.js`，客户机**不需要装 Node、不需要联网装包**。
由 `scripts/build_agent_runtime.py` 生成，`scripts/verify_offline_runtime.py` 做离线校验
（详见 `docs/agent/Q5_DELIVERY.md`；本机产物 789.4 MB / 62,543 文件）。

**为什么不塞进 NSIS**：

- 安装器会从 117 MB 涨到 ~900 MB，LZMA 压缩时间与失败面都上一个量级；
- 运行时要独立升级（dsh 版本节奏比主程序快），塞进安装包会逼着「换 dsh 就得重装整个应用」；
- 便携形态本来就适合「绿色分发」，需要的人带上 `agent-runtime/` 即可。

**怎么拿**：

```powershell
cd "D:\小光工作区\projects\stock-classroom"

# ① 组装/更新（本机需 Node 24 + 全局 dsh；约 2 分钟）
C:\Python314\python.exe scripts\build_agent_runtime.py --force
C:\Python314\python.exe scripts\build_agent_runtime.py --verify-only     # 只校验布局/版本/可启动
C:\Python314\python.exe scripts\verify_offline_runtime.py                # 离线可启动性报告（退出码 0/1）

# ② 打进发布目录（两种等价写法）
C:\Python314\python.exe scripts\build_release.py --version 5.4.0 --with-agent-runtime
C:\Python314\python.exe scripts\build_release.py --version 5.4.0 --with-agent-runtime `
    --agent-runtime-from "E:\另一台机器\agent-runtime"
```

**没带运行时会怎样**：后端按 `config.resolve_launcher()` 依次尝试
①`SC_AGENT_RUNTIME_LAUNCHER` → ②便携运行时 → ③全局 Node + npm dsh → ④PATH 里的 `dsh`；
全都不满足时驾驶舱显示「运行时不可用」，**行情/回测/模拟盘/数据更新功能不受影响**。
用户后来想补：把 `agent-runtime\` 放到 `<解压目录>\agent-runtime\`（或安装目录）重启即可，无需改配置。

---

## 6. 首次启动行为

1. **壳**（`StockClassroom.exe`）：单实例锁 → 只记忆窗口位置/大小（不记可见性）→ 显示闪屏
   （`splash.html`，25 s 内前端没报到会强制显示主窗口）→ release 构建下执行 `spawn_backend`。
2. **端口探测**：`127.0.0.1:5000` 已有后端则复用并返回（不重复拉起）。
3. **拉后端**：`stock-api.exe --port 5000`，`cwd` = sidecar 目录，注入 §4 全部 env，
   stdout/stderr 落 `stock-api.log`。
4. **首启建库**（`SC_COMPANY_AUTO_INIT=1`）：`ensure_company(<DATA>\company.db)` 建表 + 三资金簿（幂等，
   失败只告警，驾驶舱给 `company_unavailable` 引导）。
5. **首启写章程**（`SC_COMPANY_FIRST_RUN=1`）：写 DSH 公司宪章 + 7 个 inbox Source 配置，
   worker 回复落 `<DATA>\company_inbox\replies.jsonl`（daemon 线程，失败只告警）。
6. **调度**（`SC_COMPANY_SCHEDULER=1`）：复利再平衡等定时任务线程启动。
7. **运行时 + 看门狗**（`SC_AGENT_RUNTIME_AUTO_START=1` / `_WATCHDOG=1`）：
   `install_watchdog()` 立即返回（不等运行时 ready），随后在 3082 拉 dsh；
   有 `<state>\manual-stop` 标记则不自动起（用户手动停过）。
8. **前端就绪**：bootstrap 完成后调 `app_ready` → 关闪屏、显示主窗口。
   关闭按钮默认最小化到托盘（托盘菜单可退出）。

全程无需手动初始化；首启后 `data/` 下会出现 `company.db`、`company_inbox/`、`agent-runtime/` 等。

---

## 7. 开发版如何继续开发（本封装不改变这些流程）

封装只是「多了一种交付形态」，仓库内的开发流程原样保留：

```powershell
cd "D:\小光工作区\projects\stock-classroom"

# ① 后端 + 前端一体化（Flask 5000 + Vite 5173，热更新；桌面壳也可以连它）
python run_web.py --port 5000

# ② 只跑前端（配合已启动的后端）
cd web
npm run dev                    # http://localhost:5173

# ③ 桌面壳（debug 构建：spawn_backend 是 no-op，不会抢 5000 端口，也不会写发布 env）
cd web/src-tauri
cargo tauri dev

# ④ 只查编译（本交付验收用；约 40 s 首次 / 1 s 增量）
cd web/src-tauri
cargo check
```

约定：

- **不要**在开发版里指望壳自动起后端——debug 是空实现，后端由 `run_web.py` / `cargo tauri dev` 的
  `beforeDevCommand` 管理。
- 想验证「release 行为」：在仓库里临时设 §4 的 env 跑 `python run_web.py`，
  例如 `$env:SC_AGENT_RUNTIME_PORTABLE_DIR="D:\...\build\agent-runtime"`，不必真打包。
- 便携版/安装版与开发版可以同时存在，但**别同时跑两个后端占 5000**（壳会复用已有实例，行为会看起来「没生效」）。

---

## 8. 升级与回滚

### 8.1 应用（exe / 前端）

- **安装版**：退出托盘 → 双击新 `股票教室_5.4.0_x64-setup.exe` 覆盖安装（同 identifier，`currentUser`，
  不需要先卸载）。`data\` 在安装目录里，覆盖安装不会重写用户库；**但卸载器可能连目录一起删**，
  升级/卸载前请先整目录拷走 `data\`（未实测，保守处理）。
- **便携版**：解压新目录 → 把旧 `data\` 覆盖进新目录 → 旧目录整体删掉。多版本可并存（不同解压目录 = 不同数据）。
- **回滚**：装回旧版本安装器（同 identifier 覆盖），或换回旧便携目录 + 对应 `data\` 备份。

### 8.2 agent 运行时（Q5 提供）

运行时状态库在 `<DATA>\agent-runtime\state\`，二进制在 `<运行时根>`（便携目录/安装目录下的 `agent-runtime\`）。
`RuntimeManager` 提供：

- `backup_state(tag="manual")` → `<state>\backups\orchestrator-<时间戳>-<tag>.sqlite`
  （原子写 + `integrity_check`，不移动原库）；
- `rollback(backup_path)` → 校验备份 → 停运行时（停不下来就拒绝替换）→ 删旧 `-wal/-shm` → 原子覆盖；
- `upgrade(runtime_source)` → 校验来源 → 备份状态库 → 调 `build_agent_runtime.py --force --source ...`
  + `--verify-only`（也可传 `runner=` / `command=`）→ 失败自动回滚状态库；
- 审计：`<state>\upgrades.jsonl`（`action/status/stage/backup/returncode/rolled_back/detail`）。

**前置**：Windows 上运行中的 dsh 会占用 `dsh/` 下文件，升级前先停运行时（`manager.stop()`；
注意模块刻意不自动停，避免误杀正在跑的任务）。手工回滚步骤见 `Q5_DELIVERY.md` §5.2。

---

## 9. 签名现状

- **未签名**：没有 Authenticode 证书，主程序、sidecar、安装器、`node.exe` 都没有签名。
- 用户侧表现：SmartScreen 蓝框（「更多信息 → 仍要运行」）、UAC 提示发布者未知。
- 交付对账：`VERSION.json` 记录 `main_exe.sha256` / `sidecar.sha256` / 安装器 `sha256` + 体积；
  便携目录里可核对：

  ```powershell
  (Get-FileHash .\stock-api.exe -Algorithm SHA256).Hash.ToLower()
  ```

- 后续若买证书：`signtool sign /fd sha256 /tr <时间戳URL> /td sha256 <file>`，且要在 Tauri 打包**之后**
  对 exe 与安装器分别签（安装器内嵌 exe，先签 exe 再签安装器），版本更新后重签。

---

## 10. 已知限制

1. **本次未跑完整 release 构建**（Lead 负责）：验收只到 `cargo check` + `--skip-*` 组装 smoke。
   smoke 生成的 `release/股票教室-5.4.0/` 与复制进去的 5.3.0 安装器**已在验收后清理**，
   避免把 5.3.0 期二进制误当 5.4.0 发布（清理前 `VERSION.json` 的 `warnings` 已如实标注）。
   正式发布由 Lead 重跑 `cargo tauri build`（经本脚本）生成。
2. **安装版 `data\` 在安装目录内**：`%LOCALAPPDATA%` 可写没问题，但卸载是否连带删除未实测；
   更稳的做法是迁到 `%APPDATA%\com.stockclassroom.app\data`（需 Lead 决策，见 §12）。
3. **便携版不带 `backend\configs\settings.example.json`**：安装版随 resources 带；
   便携版缺它不影响运行（`settings_store.save_settings()` 会 `makedirs`），只是没有示例模板可参考。
4. **agent-runtime 默认不进安装包**：不加 `--with-agent-runtime` 时安装版 = 只能走全局 dsh 或用户手工放
   `agent-runtime\`；**加上该开关即可内置进 NSIS**（2026-11-04 接线，见 §14，安装器约 310 MB 估算）。
5. **单实例是全局的**：安装版与便携版同 identifier，不能同时运行（后启动的只唤起前一个）。
6. **端口固定**：后端 5000、运行时 3082，没做端口自适应；被别的进程占用时后端会复用（可能连到旧后端）。
7. **硬链接复制**：`release\` 与 `build\` 同盘时运行时段是硬链接（省空间/省时间），改动一侧会影响另一侧；
   要真实副本请用 `--agent-runtime-from` 指向另一份，或先复制再打包。跨盘自动回退真实复制。
8. **`--bundle` 的版本防护**：NSIS 目录里没有目标版本的安装器时，脚本**只复制最新那个并保持原名 + 告警**，
   不会把旧安装器改名成新版本（避免误标）。正式发布请先重跑 `cargo tauri build`。
9. **未接 CI**：构建是本地一条命令，没有签名/杀软扫描/自动上传制品流水线。
10. **未做安装版实机验收**：NSIS 覆盖安装、卸载残留、快捷方式、WebView2 bootstrapper 行为都未在本轮实测。

---

## 11. 本次验收记录（真实输出）

### 11.1 `python scripts/build_release.py --help` → exit 0（节选）

```
usage: build_release.py [-h] [--version VERSION] [--skip-sidecar]
                        [--skip-frontend] [--skip-tauri] [--bundle]
                        [--with-agent-runtime]
                        [--agent-runtime-from AGENT_RUNTIME_FROM] [--full]
                        [--dry-run]

股票教室一步式发布封装：sidecar → 前端 → Tauri → release/ 便携目录（+ 可选 NSIS 安装器）

options:
  -h, --help            show this help message and exit
  --version VERSION     发布版本号，如 5.4.0（缺省读 web/src-tauri/tauri.conf.json）
  ...
退出码: 0 成功 / 1 失败 / 2 参数错误
[help exit=0]
```

### 11.2 `--skip-sidecar --skip-frontend --skip-tauri --bundle`（组装 smoke）→ exit 0

```
[1/4] sidecar: package/dist/stock-api.exe
    skip（--skip-sidecar）
[2/4] frontend: npm run build（cwd=web）
    skip（--skip-frontend）
[3/4] tauri: cargo tauri build（含 NSIS 安装器）
    skip（--skip-tauri）
[4/4] assemble: release/股票教室-5.4.0
    + StockClassroom.exe（3.9 MB）
    + stock-api.exe（141.8 MB）
    - agent-runtime/ 未包含（--with-agent-runtime 未启用）
    + data/（空目录）
    + VERSION.json
    + README_使用说明.md

发布目录: release\股票教室-5.4.0
  data/               0 B（0 文件）
  README_使用说明.md      4.1 KB
  StockClassroom.exe  3.9 MB
  VERSION.json        1.2 KB
  stock-api.exe       141.8 MB
  合计                  145.8 MB

安装器: release\股票教室_5.3.0_x64-setup.exe（116.6 MB）

[WARN] web\src-tauri\target\release\StockClassroom.exe 早于 web\src-tauri\tauri.conf.json，主程序可能不是 5.4.0 构建的，正式发布请重跑 cargo tauri build
[WARN] NSIS 目录里没有 5.4.0 的安装器，已复制最新的 股票教室_5.3.0_x64-setup.exe（保持原名，不改标成新版本）；正式发布前请重跑 cargo tauri build

[OK] 发布产物已生成: release\股票教室-5.4.0
[DONE] 股票教室 5.4.0 发布封装完成
[exit=0]
```

说明：这一轮 sidecar 已换成并行 agent 新建的 141.8 MB 版本；更早一轮用的是旧 114.3 MB 版本，
那一轮多出的 `[WARN] package\dist\stock-api.exe 早于 package\stock_api.spec` 正好验证了陈旧产物告警逻辑。
**验收后 `release/` 已清理**（理由见 §10 第 1 条）。

### 11.3 `cd web/src-tauri && cargo check` → exit 0

```
    Checking stock-classroom v5.4.0 (D:\小光工作区\projects\stock-classroom\web\src-tauri)
    Finished `dev` profile [unoptimized + debuginfo] target(s) in 2.07s
[cargo exit=0]

# 当天首次全量编译
    Compiling stock-classroom v5.4.0 (D:\小光工作区\projects\stock-classroom\web\src-tauri)
    Finished `dev` profile [unoptimized + debuginfo] target(s) in 38.37s
[cargo exit=0]
```

`Cargo.lock` 里本地包条目随 `cargo check` 自动从 `5.3.0` 更新为 `5.4.0`（第三方 crate 的 5.3.0 不动）。

### 11.4 `--with-agent-runtime`（789 MB 运行时完整组装）→ exit 0

```
[4/4] assemble: release/股票教室-5.4.0
    + StockClassroom.exe（3.9 MB）
    + stock-api.exe（141.8 MB）
    + agent-runtime/（来源 build\agent-runtime）
      789.4 MB / 62543 文件
    + data/（空目录）
    + VERSION.json
    + README_使用说明.md

发布目录: release\股票教室-5.4.0
  agent-runtime/      789.4 MB（62543 文件）
  data/               0 B（0 文件）
  README_使用说明.md      4.1 KB
  StockClassroom.exe  3.9 MB
  VERSION.json        956 B
  stock-api.exe       141.8 MB
  合计                  935.2 MB
[exit=0]
```

硬链接复制 62,543 个文件耗时 **74.7 s**，`VERSION.json` 里 `agent_runtime.included=true`、
`files=62543`、`size` 按字节统计（约 789.4 MB 量级）；复制后文件数与总字节双核对通过。

### 11.5 失败语义（版本不一致）→ exit 1

```
$ python scripts/build_release.py --version 9.9.9 --skip-sidecar --skip-frontend --skip-tauri

[FAIL] 版本不一致：--version 9.9.9 与 web\src-tauri\tauri.conf.json 的 5.4.0 不同；先把 tauri.conf.json 的 version 改成目标版本
exit=1（不产生 release/ 目录）
```

---

## 12. 未实现 / 需 Lead 决策

| # | 事项 | 现状 | 建议 |
| --- | --- | --- | --- |
| 1 | 正式 5.4.0 release 构建 | 未跑（本交付只验收 `cargo check` + 组装 smoke） | Lead 跑 `scripts/build_release.py --version 5.4.0 --bundle --with-agent-runtime` |
| 2 | 安装版 `data\` 位置 | 在安装目录（`%LOCALAPPDATA%\股票教室\data`） | 若要「卸载不丢数据」，改为 `%APPDATA%\com.stockclassroom.app\data`（壳改一行数据根） |
| 3 | 安装版是否内置 agent-runtime | **已接线**：`--with-agent-runtime` 经 `--config` 合并内置（见 §14）；不加仍为 144 MB | Lead 跑 §14.1 命令；注意 `--stage-symlinks` 语义（§14.5） |
| 4 | 便携版是否带 `settings.example.json` | 未带 | 想完全对齐安装版可加一步复制（1 行） |
| 5 | 代码签名 | 未签（SmartScreen 拦） | 买 OV/EV 证书 + 签名步骤写进 CI |
| 6 | 制品归档/上传 | 脚本只产出本地目录，不压缩、不上传 | 需要的话加 `--zip` 或外部 CI 步骤 |
| 7 | CI 流水线 | 无 | GitHub Actions/内网 runner 跑同一脚本 |
| 8 | 版本号来源单一化 | 6 处版本串（conf/package/lock/Cargo/pyproject/server.py）靠脚本硬校验 conf + 其余告警 | 若要单一来源，可让脚本从 `VERSION` 文件生成（改动面更大） |
| 9 | `--full` 语义 | 实现为 `--bundle --with-agent-runtime` 的便捷开关 | 若想要「一条命令全跑重型步骤」，默认行为本来就是（不加 `--skip-*`） |

---

## 13. 5.4.0 实际封装验证（2026-11-04）

### 13.1 产物

| 产物 | 路径 | 体积 |
|---|---|---|
| NSIS 安装器 | `release/股票教室_5.4.0_x64-setup.exe` | 144.2 MB |
| 便携目录 | `release/股票教室-5.4.0/` | 1.0 GB |
| └ StockClassroom.exe | 主程序（前端内嵌） | 4.0 MB |
| └ stock-api.exe | PyInstaller onefile 后端（P0–P4 全部模块） | 141.8 MB |
| └ agent-runtime/ | Node + dsh（789.4 MB / 62543 文件） | 789.4 MB |
| └ dsh-superagent/ | 公司 AI 插件包（含 node_modules 与 skills） | 107.2 MB |
| └ data/ | 运行时数据根（首启自动建） | 空 |

后端 sidecar 冻结验收：`/api/company/{health,scheduler,first-run,alerts,init,overview}`、
`/api/agent_runtime/{status,watchdog}`、`/api/notify/list`、`/api/system/metrics` 全部 200；
`--mcp-server` 子进程模式协议握手成功（tools/list 21 个工具）。

### 13.2 封装版真机验收（便携目录启动）

```
StockClassroom.exe 启动 → stock-api.exe（--port 5000）→ DSH 运行时（3082）
runtime=ready，sources=8（market-clock + 7 个 inbox Source 全部 ready）
GET /api/company/first-run → configured=True runtime_ready=True missing=0
GET /api/company/scheduler  → thread_alive=True
GET /api/agent_runtime/watchdog → installed=True running=True
GET /api/company/overview   → books=alpha-live,alpha-paper,alpha-shadow；audit=5
data/company.db schema=v5；profile 已声明 dsh-superagent bundle 并安装成功
```

### 13.3 本轮封装踩坑与修复（都已在脚本/壳里修复）

1. **PyInstaller distpath**：默认输出到 `<cwd>/dist`，`build_release.py` 现在显式
   `--distpath package/dist --workpath package/build_api`，并有兜底复制。
2. **frozen 后 MCP 命令**：`sys.executable` 是 stock-api.exe，`-m backend.mcp_server` 会再起一个 Flask；
   现在 frozen 分支改为 `[stock-api.exe, --mcp-server]`（run_web_api.py 支持该参数进入 stdio 模式）。
3. **Windows 路径 `\?\` 前缀**：Tauri `resource_dir()/current_exe()` 返回 verbatim path，
   直接给 `dsh plugin add link:` 会被拼成非法 `link:/?/D:/...`；lib.rs 已统一 strip 前缀。
4. **pnpm 目录符号链接**：node_modules 里 `<pkg>` → `.pnpm/...` 是目录 symlink；
   普通复制/`copytree(symlinks=True)` 在 Windows 会建出"文件型 symlink 指向目录"，Node `statSync` EPERM；
   发布脚本改为手工递归复制 + `target_is_directory=True`。
5. **skills 被忽略**：早期忽略 `*.md` 导致 dsh 加载插件时 `Missing packaged file: skills/<x>/SKILL.md`；
   现只忽略源码/测试/文档目录，保留 `skills/**/SKILL.md`。
6. **旧 release 目录删不掉**：Windows 文件被残留进程占用/只读位；发布脚本加 `force_rmtree`
   （清只读+重试），复制后清目标只读位。

### 13.4 使用与数据目录

- 便携版：解压后双击 `StockClassroom.exe`；数据在解压目录 `data/`（可用桌面偏好 `data_dir` 改）。
- 安装版（NSIS）：安装到当前用户目录，数据在安装目录 `data/`（**安装器不含 agent-runtime**；
  需要公司 AI 时把 `agent-runtime/` 与 `dsh-superagent/` 复制到安装目录，或直接用便携版）。
- 开发版不受影响：`python run_web.py --port 5000`、`cd web && npm run dev`、
  `cargo tauri dev` 均与封装前一致；封装只是新增 `release/`（gitignored）与版本号。

### 13.5 已知限制

1. 未签名（SmartScreen 会拦）；无 CI/自动更新（Q5 的 upgrade/rollback 仍在运行时层）。
2. 安装器默认不带 agent-runtime/dsh-superagent（体积原因）；便携目录才开箱即用公司 AI。
   → 2026-11-04 起可用 `--with-agent-runtime` 把两者**内置**进安装器，见 §14。
3. 安装版数据目录仍在安装目录（不随卸载清理，未实测迁移到 `%APPDATA%`）。
4. 首次启动需要约 20–40s 完成 profile 供给与插件安装；期间驾驶舱可能提示"未配置"，刷新即可。
5. 便携目录 1.0GB（agent-runtime 789MB + 插件 107MB），压缩分发建议用 7z/zip。

---

## 14. 安装版内置运行时（2026-11-04 接线，未跑完整构建）

> 目标：公司内网**双击 NSIS 安装器 → 公司 AI 开箱即用**，不再要求用户另放 `agent-runtime/`。
> **默认行为不变**：不加 `--with-agent-runtime` 时安装器仍是 144 MB、不含运行时；
> `cargo tauri dev` / 普通 `cargo tauri build`（不带 `--config`）也完全不受影响。

### 14.1 构建命令

```powershell
cd "D:\小光工作区\projects\stock-classroom"

# ① 正式发布：安装器内置 789MB 运行时 + 107MB 插件（默认 materialize，原因见 §14.5）
C:\Python314\python.exe scripts\build_release.py --version 5.4.0 --bundle --with-agent-runtime

# ② 复用已暂存资源（不重复复制 ~900MB；暂存目录缺失会报错）
C:\Python314\python.exe scripts\build_release.py --version 5.4.0 --full --skip-stage

# ③ 只看接线（不写盘、不构建）
C:\Python314\python.exe scripts\build_release.py --version 5.4.0 --full --dry-run

# ④ 单独暂存 / 核对（排障用；默认 preserve，与便携目录同构）
C:\Python314\python.exe scripts\stage_tauri_resources.py --version 5.4.0 --dry-run
C:\Python314\python.exe scripts\stage_tauri_resources.py --version 5.4.0
C:\Python314\python.exe scripts\stage_tauri_resources.py --no-agent-runtime          # 只暂存插件（约 10s）
C:\Python314\python.exe scripts\stage_tauri_resources.py --symlinks materialize     # 安装器用的形态
```

| 参数 | 含义 |
| --- | --- |
| `--with-agent-runtime` / `--full` | 安装器**内置**运行时 + 插件（同时仍复制进便携目录，两不误） |
| `--skip-stage` | 跳过暂存，直接复用 `web/src-tauri/resources/`（调试/重跑） |
| `--stage-symlinks materialize` | **缺省**：pnpm 目录链接展开成真实目录（安装器可用，插件 422.8 MB / 30,302 文件） |
| `--stage-symlinks preserve` | 保留目录符号链接（与便携目录逐字节同构；**安装器里会丢，见 §14.5**） |
| `stage_tauri_resources.py --symlinks` | 单独暂存时的链接模式，缺省 `preserve`（便于核对 LinkType） |

### 14.2 接线原理（`tauri.conf.json` 不动）

1. `scripts/stage_tauri_resources.py`（新增，纯标准库）把两个目录暂存到
   `web/src-tauri/resources/{agent-runtime,dsh-superagent}`；**幂等**：`.stage-manifest.json`
   记录「来源 + 模式 + 源/目标文件数与字节数」，全对得上就跳过，不一致就 `force_rmtree` 重建。
2. `scripts/build_release.py::step_stage` 生成 `web/src-tauri/target/tauri.resources.conf.json`
   （只含增量，156 B，gitignored）：

   ```json
   {
     "bundle": {
       "resources": {
         "resources/agent-runtime": "agent-runtime",
         "resources/dsh-superagent": "dsh-superagent"
       }
     }
   }
   ```

3. `cargo tauri build --config <该文件>`（tauri-cli 2.10.1）：
   `--config` 的值**以 `{` 开头才当 JSON 串**，否则按文件路径读（JSON/JSON5/TOML），
   随后与 `tauri.conf.json` 做 **JSON Merge Patch（RFC 7386）**。
   `bundle.resources` 两侧都是对象 → **递归合并**，既有的 `stock-api.exe`、
   `settings.example.json` 两条保留（脚本会先校验 base 的 `resources` 是 **map**；
   若是 list 会被整体替换，脚本直接 `[FAIL]`）。
4. 键**相对 `web/src-tauri`**（不是 `../resources`）：tauri-cli 打包前
   `set_current_dir(dirs.tauri)`，资源遍历用 glob/walk 吃相对路径 ——
   与 `tauri.conf.json` 里既有的 `"../../package/dist/stock-api.exe"` **同一基准**。
   路径写错会在打包阶段报 `ResourcePathNotFound`（不会静默产出小安装器）；脚本另外先做一次
   「JSON 合法 + 每个源路径 `is_dir()` + 回读一致」的校验，错了在构建前就停。

> `--config` 这条路是**唯一**不改 `tauri.conf.json` 又能加资源的办法；直接改 conf 会让
> `cargo tauri dev` / 普通构建也去扫 900MB 资源。

### 14.3 安装后布局与探测顺序

```
<安装目录>\                      （NSIS installMode=currentUser → %LOCALAPPDATA%\股票教室）
├─ StockClassroom.exe
├─ stock-api.exe
├─ backend\configs\settings.example.json
├─ agent-runtime\               789.4 MB / 62,543 文件（node.exe + dsh/lib/bin.js + dsh\node_modules）
├─ dsh-superagent\              422.8 MB / 30,302 文件（materialize，无符号链接）
└─ data\                        运行期建（company.db / company_inbox / agent-runtime 状态）
```

壳（`web/src-tauri/src/lib.rs::spawn_backend`，**只在 release 构建**）的探测：

| 目标 | 探测顺序 | 命中后注入 |
| --- | --- | --- |
| 运行时 | `<sidecar 目录>\agent-runtime` → `<StockClassroom.exe 目录>\agent-runtime`；`node.exe` **且** `dsh\lib\bin.js` 都存在才算 | `SC_AGENT_RUNTIME_PORTABLE_DIR` |
| 插件 | `<sidecar 目录>\dsh-superagent` → `<exe 目录>\dsh-superagent`；`package.json` 存在即算 | `SC_AGENT_RUNTIME_BUNDLE` |

安装版里 sidecar 与主程序同层（资源映射到安装根），所以两条探测指向同一个目录；便携版走第二条。
`lib.rs` 本轮**未改**（探测逻辑早已就绪）。

### 14.4 体积（实测暂存 + 抽样压缩率推算）

| 项目 | 大小 | 说明 |
| --- | --- | --- |
| 现有安装器（不含运行时） | **144.2 MB** | 141.8 MB sidecar（PyInstaller 已压缩）+ 4.0 MB 主程序 |
| agent-runtime 暂存 | **789.4 MB / 62,543 文件** | 硬链接复制，同盘 0 额外占盘；79.2 s |
| dsh-superagent（preserve） | **107.2 MB / 5,633 文件 / 800 目录链接** | 9.5 s |
| dsh-superagent（materialize） | **422.8 MB / 30,302 文件 / 0 链接** | 62.2 s；硬链接展开，不额外占盘 |
| **安装器估算** | **≈ 310 MB（preserve）/ ≈ 345 MB（materialize），区间 280–380 MB** | Tauri NSIS 模板是 `SetCompressor /SOLID "lzma"`（`compression: "lzma"`）：JS/JSON 实测 8.91x（120 MB 样本）、`node.exe` 3.98x、PE/dll 按 ~3.5x 估；materialize 多出的 315 MB 也是 JS 文本，按 8.8x 估 ≈ +36 MB |
| **安装后占用** | **≈ 1.36 GB**（materialize）/ **1.04 GB**（preserve，但插件不可用） | 146 MB 程序 + 789.4 MB 运行时 + 插件 |

> 早先的「600–900 MB」是**未压缩**口径的估算；Tauri NSIS 用 `compression: "lzma"`，
> 789 MB 运行时里 419.7 MB 是 JS/JSON（8.9x）、269.9 MB 是 8 个 PE 文件（~4x），
> 所以压缩后只有 ~150 MB。真实数字以 Lead 的构建产物为准（本轮不跑完整构建）。

### 14.5 符号链接陷阱（**必须知道**，否则装完插件是坏的）

`dsh-superagent/node_modules` 是 pnpm 布局：源里 **800 个目录符号链接**
（`node_modules/<pkg>` → `.pnpm/<pkg>@<ver>/node_modules/<pkg>`，含 zod/proper-lockfile 等）。
`_copy_tree_preserving_symlinks` 能把它们原样重建（`LinkType=SymbolicLink`、`Mode=d----l`），
**但 Tauri 打安装包时的资源遍历会把它们全部丢掉**：

- `tauri-utils 2.8.3` `ResourcePathsIter::next_current_iter` 对每个条目做
  `if entry.is_dir() { skip }`，而 `Path::is_dir()` **跟随**符号链接 → 目录链接被当成"目录"跳过；
- `walkdir` 默认 `follow_links(false)`，也不会进入链接指向的目录；
- 本机复刻该算法（walk + `is_dir()`）实测：**5,633 个文件被收进资源，800 个目录链接全部丢弃**
  （`node_modules\{jsdom,proper-lockfile,react,react-dom,tsdown,typescript,vitest,zod}` 全丢）。

装出来会怎样：`.pnpm` 的真实内容在，但 `node_modules/zod` 这类入口不存在 →
dsh 加载插件 `Cannot find module` → 公司 AI 不可用（**构建不会报错**，属于静默坑）。

所以：
- `build_release.py --stage-symlinks` **缺省 `materialize`**：暂存时把链接展开成真实目录
  （文件用硬链接，不额外占盘），安装器里 0 符号链接，Node 解析正常；
- `stage_tauri_resources.py --symlinks` 缺省 `preserve`，只为让暂存目录与便携目录同构、
  便于核对链接类型；用它打安装包时脚本会打印 `[WARN] ... 打安装包请用 --symlinks materialize`。

> 更省的替代方案（需 Lead 决策，不改本仓）：在 fork 里 `pnpm deploy --prod` 产出一个
> **无符号链接、仅生产依赖** 的插件目录（预计 20–40 MB），再内置 —— 安装器与安装后占用都会明显变小。
> 本轮不实施（改 fork 的构建产物形态，超出「只接线」范围）。

### 14.6 失败回退（任何一步不满足都不产出坏安装器）

| 场景 | 行为 |
| --- | --- |
| 没加 `--with-agent-runtime` | 完全走旧路径（`step_tauri` 不生成 `--config`），安装器 144 MB |
| 运行时源缺 `node.exe` / `dsh/lib/bin.js` | `stage_tauri_resources.py` 直接 `[FAIL]`（提示 `build_agent_runtime.py --force`），不构建 |
| 插件源缺 `package.json` | `[WARN]` 并跳过插件；安装器仍内置运行时（公司 AI 只缺插件，会提示未配置） |
| `--skip-stage` 但没有暂存目录 | `[FAIL]`，提示去掉 `--skip-stage` |
| 合并后源路径不存在 / base `resources` 不是 map | 构建前 `[FAIL]`（`write_tauri_resources_config` 校验） |
| 运行时装上了但用户嫌大 | 可卸载重装不加该开关的安装器；或删掉 `<安装目录>\agent-runtime`、`dsh-superagent` 后重启（壳探测不到 → 回退全局 dsh，驾驶舱提示「运行时不可用」，行情/回测不受影响） |

> 对开发版的一个副作用（功能无关，只影响 dev 启动/监听开销）：`cargo tauri dev` 会监听整个
> `web/src-tauri` 目录，**暂存目录存在时**（materialize 形态约 9.3 万文件 / 5 千目录）会被一起纳入
> 文件监听。日常开发可以：① 删掉 `web/src-tauri/resources/`（随时可重建），或
> ② `cargo tauri dev --no-watch`。普通 `cargo tauri build`（不带 `--config`）完全不看这个目录。

### 14.7 本轮验证记录（真实输出，**未跑** `cargo tauri build`）

- `stage_tauri_resources.py --dry-run` → exit 0：agent-runtime 789.4 MB / 62,543 文件、
  dsh-superagent 107.2 MB / 5,633 文件（链接 800），合计 896.7 MB / 68,176 文件。
- 真实暂存：插件 9.5 s（800 目录链接，`LinkType=SymbolicLink`、`Mode=d----l`、
  `Attributes=Directory,ReparsePoint`）；运行时 79.2 s（62,543 文件硬链接）；
  **第二次运行 7.0 s，两项都 `skip`**（幂等）。
- `--symlinks materialize`（临时目标）：422.8 MB / 30,302 文件、**reparse point 0**、62.2 s；再跑 `skip`。
- `--config` JSON：156 B，`json.loads` 通过；按 RFC 7386 合并后 `bundle.resources` 4 条齐全
  （`stock-api.exe` / `settings.example.json` 未丢）；两个源目录 `is_dir()` 均 True。
- `cd web/src-tauri && cargo check` → exit 0（只有既有的 `unused import: Path` 警告，与本轮无关）。
- `build_release.py --help` exit 0；`--dry-run`（默认）与旧版输出一致；
  `--full --dry-run` 打印暂存 + 合并配置 + `cargo tauri build --config ...`；
  `--full --skip-stage --dry-run` 打印"复用已有暂存目录"。

### 14.8 风险与未决（Lead 决策）

1. **构建耗时**：未实测。NSIS 要压缩 ~1.2 GB、~93,000 个文件条目（64% 来自运行时），
   预计 `cargo tauri build --bundle` 比原来慢 **数倍**（粗估 10–25 min，含 LZMA 与 NSIS 编译）；
   建议首跑留足磁盘（临时 ~3 GB）与时间，并观察 NSIS 脚本生成阶段。
2. **安装路径/卸载清理**：仍是安装目录内存数据（`%LOCALAPPDATA%\股票教室`），
   卸载是否连带删 `data\` 与 1.2 GB 资源**未实测**；资源放在安装目录内会随卸载一起走（合理），
   但用户数据也可能被带走 → 建议后续把 `data\` 迁到 `%APPDATA%`（壳改一行）。
3. **MAX_PATH**：暂存后最长绝对路径 250–255 字符（`resources` 根 72 字符 + 相对 182）；
   安装目录 `%LOCALAPPDATA%\股票教室` 更短，估算 ~232 字符，**贴近 260 上限**。
   materialize 后最深路径相当（链接展开一层换一层），但**文件数 5.4 倍**。
   若目标机器关闭了长路径支持，NSIS 或首次运行可能踩坑 —— 建议首跑在干净机器上验。
4. **安装器体积/时间预计** ≈310 MB（preserve）/ ≈345 MB（materialize），区间 280–380 MB，
   比"600–900 MB"的旧估算低 —— 原因是 Tauri NSIS 用的是 `SetCompressor /SOLID lzma`，
   789 MB 运行时里 419.7 MB 是 JS/JSON（实测 8.9x）。真实数字以构建产物为准。
5. **插件形态**：materialize 让安装后占用多 315 MB；若在意体积，走 §14.5 末尾的 fork 侧
   `pnpm deploy --prod` 方案（需 Lead 在 fork 仓库做，不改本仓）。
6. **未做安装版实机验收**：NSIS 覆盖安装、卸载残留、首次启动探测 `agent-runtime` 是否命中，
   都要等 Lead 的完整构建 + 一台干净机器。

---

## 15. 实测记录：安装版内置运行时（2026-11-04）


- 暂存：`agent-runtime/` 789.4 MB / 62,543 文件；`dsh-superagent/` materialize 后
  422.8 MB / 30,302 文件（逻辑 1.2 GB，92,845 条目）。
- 构建：`cargo tauri build` 编译 6m55s；NSIS（solid LZMA，压缩 ~1.2GB）约 28 分钟实际耗时；
  产物 **`release/股票教室_5.4.0_x64-setup.exe` = 274.4 MB**（估算 280–380MB 区间内）。
- 便携目录：1.0 GB（agent-runtime 789MB + dsh-superagent 107MB + exe/sidecar）。
- 关键排错：
  1. Tauri 的 `beforeBuildCommand` 在带 `--config` 时会再次执行 `npm run build`，
     且 cwd 在暂存目录存在时解析到 `resources/dsh-superagent`（跑成 tsdown 构建失败）；
     `build_release.py` 在合并配置里把 `build.beforeBuildCommand` 覆盖为 `node -e "process.exit(0)"`
     （前端已由脚本 [2/4] 构建）。
  2. Tauri 资源遍历会丢弃 pnpm 目录符号链接（`Path::is_dir()` 跟随链接后 skip），
     暂存改用 `materialize`（展开真实目录+硬链接），安装后插件可正常加载。
  3. 冻结 sidecar 的 `--mcp-server` 模式（复用同 exe 作 stdio 子进程）已实测可用
     （21 个 MCP 工具）。
- 验证：便携版启动后 `first-run configured=True`、8 Source ready、watchdog installed/running；
  冻结后端 P6 `POST/GET /api/company/replies/human` 可用，seq 修复行为（legacy 行 1.79e12 →
  新行 1.79e12+1）在冻结 exe 上复现。
- 最终复测（07:08 重打，含 P6-1 新 sidecar）：安装器 **274.3 MB**；静默安装到临时目录后
  `StockClassroom.exe` / `stock-api.exe` / `agent-runtime/`（62,543 文件，node.exe + dsh/lib/bin.js）/
  `dsh-superagent/`（30,302 文件，含 package.json、lib/、skills/**/SKILL.md）全部就位；
  `uninstall.exe /S` 静默卸载后目录可清理干净。
