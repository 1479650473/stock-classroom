# Q5 交付：可移植 agent 运行时（打包 / 启动优先级 / 升级回滚 / 离线校验）

- 日期：2026-11-03
- 范围：Q5 交付件。只动 `scripts/build_agent_runtime.py`、`scripts/verify_offline_runtime.py`、
  `backend/agent_runtime/{config,manager}.py` 与其单测、本文件；不动前端 / MCP / company。
- 构建机：Windows x64，Python 3.14.3，Node v24.21.0（`C:\nvm4w\nodejs\node.exe`），
  dsh 0.2.1-rc.5（`%APPDATA%\npm\node_modules\@deepseek-ai\dsh`）。
- 结论：**便携运行时 789.4 MB / 62,543 文件；在没有系统 Node、没有网络的环境下
  `dsh --version` 与 `dsh <profile> --dump-config` 均退出码 0；91 个单测全绿（含 Q5 新增 29 个）。**

---

## 1. 交付物清单

| 文件 | 变更 | 行数 | 说明 |
| --- | --- | --- | --- |
| `scripts/build_agent_runtime.py` | 新增 | 587 | 组装/校验便携运行时（原子替换、`--force`、`--verify-only`） |
| `scripts/verify_offline_runtime.py` | 新增 | 472 | 离线可启动性检查，输出 JSON 报告，退出码 0/1 |
| `backend/agent_runtime/config.py` | 修改 | 399 | `resolve_launcher` 改为四级优先级 + `portable_launcher()` |
| `backend/agent_runtime/manager.py` | 修改 | 1338 | `backup_state` / `rollback` / `upgrade` + `upgrades.jsonl` 审计 |
| `backend/agent_runtime/tests/test_agent_runtime.py` | 修改 | 1419 | 新增 29 个单测（启动优先级 7、备份 6、回滚 6、升级 10） |
| `docs/agent/Q5_DELIVERY.md` | 新增 | 405 | 本文件 |

`build/` 已在 `.gitignore` 第 7 行忽略（`git check-ignore` 实测命中 `build/agent-runtime/VERSION.json`），
**打包产物不入库**；本交付没有 commit。

---

## 2. 打包布局

`python scripts/build_agent_runtime.py --force` 产出：

```
build/agent-runtime/                     789.4 MB / 62,543 文件
├─ node.exe                              89.2 MB（93,580,104 B），v24.21.0
├─ dsh/                                  700.2 MB / 62,541 文件（npm 全局安装整包）
│  ├─ lib/bin.js                         11,772 B，dsh 入口
│  ├─ lib/*.js                           启动器与 dump-config/plugin 片段
│  ├─ node_modules/                      195 个顶层条目（含 @scope 目录与包）
│  └─ package.json                       0.2.1-rc.5（版本来源）
└─ VERSION.json                          202 B
```

`VERSION.json`（真实内容）：

```json
{
  "dsh_version": "0.2.1-rc.5",
  "node_version": "v24.21.0",
  "built_at": "2026-11-03T08:22:22+08:00",
  "source": "C:\\Users\\Lenovo\\AppData\\Roaming\\npm\\node_modules\\@deepseek-ai\\dsh"
}
```

### 2.1 复制规则

- **整包复制**：`lib/`、`node_modules/`、`package.json`、`LICENSE`、README 全部照抄。
  `bin.js` 的 `import "@deepseek-ai/dsh-app-boot"` 等按 Node 的相对解析规则在
  `build/agent-runtime/dsh/node_modules/` 里找到，**不依赖客户机的任何全局包**。
- **平台二进制原样复制**：源树里实测 19 个 `.node`/`.exe`
  （`node-pty/prebuilds/*` 与 `third_party/conpty/*`、`sharp-win32-x64`、`koffi-win32-x64`、
  `ripgrep-win32-x64/rg.exe`、`sherpa-onnx-win-x64`、`libreoffice-kit-win32-x64` 等），
  不筛选、不改名、不做 strip。
- **保留目录结构**：用 `shutil.copy2` 逐文件复制（`shutil.copytree` 保留子目录），
  没有“拉平”或“只拷 .js”的优化；复制完成后核对（文件数 + 总字节）与源一致才继续。
- **来源**：`--source`（显式，非法直接报错，不静默回退）→ `SC_AGENT_RUNTIME_DSH_BIN`
  → `%APPDATA%\npm\node_modules\@deepseek-ai\dsh`；`--node` → PATH → `%ProgramFiles%\nodejs`。
  本机 `C:\nvm4w\nodejs\node.exe` 是 nvm 的符号链接，复制的是它指向的真实二进制
  （副本不依赖 nvm；脚本不 `resolve()` 该路径，避免 nvm 目标目录名乱码进入记录）。

### 2.2 原子替换与失败语义

```
dest 同级：.agent-runtime.tmp-<pid>/   ← 先完整复制 + 校验
                    ↓ 校验通过
旧目录 → .agent-runtime.old-<pid>-<ts>/（同盘 rename 留一手）
.tmp-… → dest（os.replace 换名）
删除 .old-…
```

- 任一步失败：删除临时目录，**旧运行时原样保留**，stderr 打出 `[FAIL]`，退出码 1。
- `--force` 覆盖已存在目录；目录存在且未加 `--force` 直接报错。
- 脚本启动时会清理上次崩溃留下的同名 `.tmp-*` / `.old-*`（单实例假设，见 §10 第 9 条）。

### 2.3 命令

```powershell
cd "D:\小光工作区\projects\stock-classroom"
C:\Python314\python.exe scripts\build_agent_runtime.py --force          # 组装（约 2 分钟）
C:\Python314\python.exe scripts\build_agent_runtime.py --verify-only    # 只校验
C:\Python314\python.exe scripts\build_agent_runtime.py --json ...       # 机器可读摘要
```

`--verify-only` 校验四项：布局、`VERSION.json`（四个字段 + ISO 时间）、
`node.exe` 可执行且 `node --version` 与记录一致、`dsh/lib/bin.js` 存在且
包内 `package.json` 版本与 `VERSION.json` 一致；默认再跑一次
`node.exe dsh/lib/bin.js --version`（`--skip-boot-check` 可跳过）。

---

## 3. 启动优先级（`RuntimeConfig.launcher` → `config.resolve_launcher()`）

| 级别 | 条件 | 返回值 | 说明 |
| --- | --- | --- | --- |
| ① 显式覆盖 | `SC_AGENT_RUNTIME_LAUNCHER` 非空 | 环境变量里的 argv | JSON 数组或带引号命令（`_split_command`）；压过一切 |
| ② 便携运行时 | `<repo>/build/agent-runtime/node.exe` **且** `<repo>/build/agent-runtime/dsh/lib/bin.js` 都存在 | `[<portable>/node.exe, <portable>/dsh/lib/bin.js]` | 默认交付形态；客户机无需系统 Node；可用 `SC_AGENT_RUNTIME_PORTABLE_DIR` 改根目录 |
| ③ 全局 Node + npm 安装 | `shutil.which("node")` 命中，且 `SC_AGENT_RUNTIME_DSH_BIN` 或 `%APPDATA%/npm/node_modules/@deepseek-ai/dsh/lib/bin.js` 存在 | `[node, <bin.js>]` | 开发机 / 本机全局安装 |
| ④ PATH 的 dsh | PATH 上有 `dsh` / `dsh.cmd` | `[<dsh 路径>]` | 最后兜底（仍是完整 CLI，无需 node 显式路径） |
| 失败 | 以上都不满足 | 抛 `ConfigError` | 错误信息提示设置环境变量或先跑打包脚本 |

要点：

- ② **优先于** ③：本机一旦生成 `build/agent-runtime`，Q1–Q4 的 `RuntimeManager` 也会默认用
  便携运行时（同一 dsh 版本，行为一致）；要强制走全局安装，设 `SC_AGENT_RUNTIME_LAUNCHER`
  或临时改 `SC_AGENT_RUNTIME_PORTABLE_DIR` 指向空目录。
- ② 只认“两个文件同时存在”，半成品目录（只有 `bin.js` 或只有 `node.exe`）会自动降级到 ③，
  不会把启动带偏（单测 `test_incomplete_portable_falls_back_to_global_node`）。
- 单测共 7 个，覆盖四级各一条、显式覆盖压过便携、`SC_AGENT_RUNTIME_PORTABLE_DIR`、
  四级全空报错、`RuntimeConfig.launcher` 属性联动。

---

## 4. 升级流程（`RuntimeManager.upgrade`）

前置：**先停运行时**（`manager.stop()`）。Windows 上运行中的 dsh 会占用 `dsh/` 下的文件，
打包脚本换目录会失败；本模块刻意不自动停（避免用外部命令替换运行时却误杀正在跑的任务）。

```python
from backend.agent_runtime import RuntimeConfig, RuntimeManager

manager = RuntimeManager(RuntimeConfig())   # 默认读 SC_AGENT_RUNTIME_* 环境变量
manager.stop()                              # 1) 停运行时
result = manager.upgrade(r"<新版 dsh 包目录或便携运行时根目录>")
# result.ok / result.backup_path / result.returncode / result.audit_file
manager.start()                             # 2) 起新版本
```

`upgrade(runtime_source)` 的编排（只做三件事，替换二进制交给打包脚本）：

1. **归一来源**：接受 dsh 包目录、便携运行时的 `dsh/` 子目录、便携运行时根目录；
   不合法立刻失败并写审计（`stage=validate`），**不备份、不执行任何命令**。
2. **备份状态库**：`backup_state(tag="upgrade")` →
   `<state_dir>/backups/orchestrator-<时间戳>-upgrade.sqlite`；
   备份失败则中止（`stage=backup`）。
3. **调用替换动作**（三选一，优先级从高到低）：
   - `runner=callable(path)`：进程内回调，返回非 0 视为失败；
   - `command=[...]`：外部命令，`runtime_source` 作为最后一个参数追加；
   - 默认：`python scripts/build_agent_runtime.py --force --source <source>`，
     成功后追加 `--verify-only`（`verify=False` 可跳过）。
4. **成功**：写 `{"action":"upgrade","status":"ok","stage":"apply",...}` 审计，返回 `UpgradeResult`。
5. **失败**：自动 `rollback(备份)` 恢复状态库，再写
   `{"action":"upgrade","status":"failed","rolled_back":true,...}`；
   抛 `UpgradeError`（`.result` 带上备份路径与回滚结果）。

默认命令等价于手工执行：

```powershell
C:\Python314\python.exe scripts\build_agent_runtime.py --force --source "D:\new-dsh-package"
C:\Python314\python.exe scripts\build_agent_runtime.py --verify-only
```

注意：升级只回滚**状态库**；二进制回滚靠打包脚本的原子性（新目录校验通过才换名，
失败不动旧目录）。如果需要保留旧二进制做人工回退，升级前自行复制
`build/agent-runtime`（见 §10 第 7 条）。

---

## 5. 回滚流程（`backup_state` / `rollback`）

### 5.1 备份（`backup_state(tag="manual")`）

1. 目标：`<state_dir>/backups/orchestrator-<YYYYmmddTHHMMSS>-<tag>.sqlite`，
   `tag` 里的非法文件名字符替换为 `-`（`../evil` 这类无法逃出 backups 目录）。
2. WAL 处理：先 `PRAGMA wal_checkpoint(TRUNCATE)`；checkpoint 因运行时占用失败时只告警，
   继续用 sqlite3 **backup API** 生成一致快照（WAL 里未 checkpoint 的行也会进备份，有单测）。
3. **原子性**：先写同目录临时文件 `.<stem>.tmp-<pid>`，`PRAGMA integrity_check` 通过后
   `os.replace` 到最终名字；失败删临时文件——备份目录里不会出现半截 `.sqlite`。
4. **不移动、不修改原库**；同一秒内重名自动追加 `-2` / `-3`。

### 5.2 回滚（`rollback(backup_path)`）

1. 校验备份存在；
2. `PRAGMA integrity_check`（`file:…?mode=ro&immutable=1`，只读且不产生 `-wal/-shm` 边车）；
3. 运行时在跑则先 `stop()`；**停不下来就拒绝替换**（不冒险写坏库）；
4. 备份 `copy2` 到 `<state_dir>/orchestrator.sqlite.restore-tmp`，再校验一次副本；
5. 删除旧库的 `-wal` / `-shm`（不删的话新库会套用旧 WAL，等于写坏）；
6. `os.replace` 原子覆盖 `orchestrator.sqlite`；
7. 写审计：成功 `{"action":"rollback","status":"ok","rolled_back":true,...}`，
   失败也写一行 `status=failed` 后抛 `RollbackError`（原库保持不动）。

手工回滚（没有 Python 环境时；注意手工步骤没有 integrity_check 与审计）：

```text
1) 停运行时（manager stop 或 taskkill /PID <pid> /T /F）
2) 删除 orchestrator.sqlite-wal / orchestrator.sqlite-shm
3) 把 backups/orchestrator-<ts>-<tag>.sqlite 复制为 orchestrator.sqlite
4) 启动运行时
```

### 5.3 审计格式（`<state_dir>/upgrades.jsonl`）

每行一个 JSON 对象，字段固定：

| 字段 | 含义 |
| --- | --- |
| `ts` | 本地时区 ISO 时间 |
| `action` | `upgrade` / `rollback` |
| `status` | `ok` / `failed` |
| `stage` | `validate` / `backup` / `apply`（失败发生在哪一步；成功为 `apply`） |
| `tag` | 备份标签 |
| `runtime_source` | 归一后的来源目录 |
| `backup` | 备份文件路径（无备份为 null） |
| `returncode` | 最后一条升级命令退出码 |
| `rolled_back` | 本次操作是否伴随/完成了回滚 |
| `detail` | 人读说明（失败原因、回滚结果） |

单测覆盖：备份原子性、WAL 未 checkpoint 行、损坏库/损坏备份、`integrity_check`、
回滚成功/备份缺失/运行时拒绝停止、升级失败自动回滚、外部命令非 0、审计行数与字段。

---

## 6. 离线边界（诚实清单）

### 6.1 已证明（本机实测，见 §8）

- 便携 `node.exe` + `dsh/lib/bin.js` 在 **无效代理**（`HTTP_PROXY` / `HTTPS_PROXY` / `ALL_PROXY`
  均为 `http://127.0.0.1:9`、`NO_PROXY=''`、`NODE_USE_ENV_PROXY=1`、无 `DEEPSEEK_API_KEY`）下
  执行 `--version` → `0.2.1-rc.5`，exit 0，0.17 s；
- 全新临时 `DSH_HOME` 下走真实 `RuntimeManager.ensure_profile()`（不是 mock）生成 profile，
  `cordis.patch.yml` 1008 B；
- `node.exe dsh/lib/bin.js <profile> --dump-config` exit 0，stdout 45,105 B，
  合成配置里含 `webserver` 条目（`--dump-config` stderr 有 3 条
  `patch: entry "dsh-superagent*" not found`——web 模板没有该 bundle，属预期，不影响退出码）；
- 以上输出里没有 `ENOTFOUND / EAI_AGAIN / ECONNREFUSED / fetch failed / getaddrinfo` 等联网痕迹；
- 打包脚本自检也会跑一次 `node.exe dsh/lib/bin.js --version`（构建期同样不需要网络）。

### 6.2 未证明 / 明确不在范围

1. **真实模型调用必须联网**：DeepSeek API 不可能是离线的；离线只保证 dsh 启动、
   profile 生成、配置合成。
2. **领域 bundle 不在便携包内**：`dsh-superagent` 等需要
   `dsh plugin --profile <p> add link:<dir>`（pnpm，可能联网）装进 profile；
   离线检查显式跳过（`bundle_link` 指向不存在目录），所以 dump-config 会报上面三条 warn。
3. **不启动 Web 服务器 / 不等管理 API ready**：按任务要求“不真正长时间跑”，
   只验证启动前置与配置；长跑、端口、health API 由 Q1–Q4 验收覆盖。
4. **Python 后端仍需系统 Python 3.14**：本交付只把 Node + dsh 便携化；
   RuntimeManager、公司服务、领域 MCP 都还是 Python 进程。
5. **没有做网络层隔离实测**：只用代理环境变量 + 无凭据做启发式；没有拔网线/防火墙级验证。
6. **dsh 插件级懒下载**：个别插件在首次使用某能力时可能自行下载资源，未逐个验证。

---

## 7. 签名现状（无证书，仅登记 SHA256）

- 没有代码签名证书，**未做 Authenticode 签名**；`node.exe` 是官方 Node 二进制（本机复制），
  dsh 是 npm 包内容，均未二次打包/改写。
- 交付时以 SHA256 对账（本机实测，2026-11-03 构建）：

| 文件 | 大小 | SHA256 |
| --- | --- | --- |
| `node.exe` | 93,580,104 B | `ba4e6d110e8c1592a1ecd390f6b05f3da124b13871a5be62b341a07a853c6c32` |
| `dsh/lib/bin.js` | 11,772 B | `80112efe368efb1a39720c7ada0af00442e5131fb2744edaaff8a3e8bb499e6f` |
| `dsh/package.json` | — | `b10673ea6c4e20cc10da6ef20130b6ece3142cba8003b50e0d5ded25fc388b5b` |
| `VERSION.json` | 202 B | `5c6011b126fc4df38e19eae2763e176e7172edbece935193b2836dd322dd6cd3` |

核对命令：

```powershell
Get-FileHash build\agent-runtime\node.exe -Algorithm SHA256
C:\Python314\python.exe scripts\build_agent_runtime.py --verify-only
C:\Python314\python.exe scripts\verify_offline_runtime.py   # 报告里带 4 个哈希
```

`dsh_version` / `node_version` 都会与 `VERSION.json` 交叉校验，篡改文件或换版本会被
`--verify-only` 抓住；但**哈希本身没有签名保护**，需要额外可信渠道（内网分发/校验清单）。

---

## 8. 验收记录（真实输出）

### 8.1 四条验收命令

```text
> C:\Python314\python.exe scripts\build_agent_runtime.py --force
来源 dsh：C:\Users\Lenovo\AppData\Roaming\npm\node_modules\@deepseek-ai\dsh（0.2.1-rc.5）
来源 node：C:\nvm4w\nodejs\node.EXE（v24.21.0）
目标目录：D:\小光工作区\projects\stock-classroom\build\agent-runtime
1/4 复制 node.exe …
2/4 复制 dsh 整包（62541 个文件，700.2 MB）…
  … 已复制 60000 个文件
3/4 校验临时运行时 …
4/4 原子替换目标目录 …
便携运行时：D:\小光工作区\projects\stock-classroom\build\agent-runtime
  [PASS] layout / version_json / node_exe / dsh_bin_js / dsh_package_version / boot_version
版本：dsh 0.2.1-rc.5 / node v24.21.0 / built_at 2026-11-03T08:22:22+08:00
体积：789.4 MB（62543 个文件）
耗时：117.3 秒
  sha256 node.exe: ba4e6d110e8c1592a1ecd390f6b05f3da124b13871a5be62b341a07a853c6c32
  sha256 dsh/lib/bin.js: 80112efe368efb1a39720c7ada0af00442e5131fb2744edaaff8a3e8bb499e6f
  sha256 VERSION.json: 5c6011b126fc4df38e19eae2763e176e7172edbece935193b2836dd322dd6cd3
结论：OK
```

```text
> C:\Python314\python.exe scripts\build_agent_runtime.py --verify-only
便携运行时：D:\小光工作区\projects\stock-classroom\build\agent-runtime
  [PASS] layout: D:\小光工作区\projects\stock-classroom\build\agent-runtime
  [PASS] version_json: {... "dsh_version": "0.2.1-rc.5", "node_version": "v24.21.0" ...}
  [PASS] node_exe: v24.21.0（89.2 MB）
  [PASS] dsh_bin_js: 11772 字节
  [PASS] dsh_package_version: 0.2.1-rc.5
  [PASS] boot_version: exit 0；输出 ['0.2.1-rc.5']
结论：OK
```

```text
> C:\Python314\python.exe -m unittest backend.agent_runtime.tests.test_agent_runtime -v
...
Ran 91 tests in 19.768s
OK
```

```text
> C:\Python314\python.exe scripts\verify_offline_runtime.py
（stderr 进度）
[PASS] layout: D:\小光工作区\projects\stock-classroom\build\agent-runtime
[PASS] layout:version_json / layout:node_exe / layout:dsh_bin_js / layout:dsh_package_version / layout:versions
[PASS] offline_version: exit=0；输出=['0.2.1-rc.5']；耗时 0.17s
[PASS] profile_created: created=True；patch=1008 字节
[PASS] dump_config: exit=0；stdout 45105 字节
[PASS] network_isolation: proxy=http://127.0.0.1:9 NO_PROXY='' NODE_USE_ENV_PROXY=1；version=True dump_config=True；未见联网痕迹
（stdout JSON，摘要）
{
  "ok": true,
  "runtime": {"dsh_version": "0.2.1-rc.5", "node_version": "v24.21.0",
              "files": 62543, "size_mb": 789.4, "sha256": {...}},
  "checks": [10 项全部 ok],
  "network_probe": {"version_exit": 0, "dump_config_exit": 0, "suspicious_markers": []},
  "warnings": ["真实模型调用必须联网…", "领域 bundle 需另装…", "未做代码签名…"],
  "elapsed_s": 2.98
}
退出码 0
```

### 8.2 “失败不留半成品”实测

用一个故意启动失败的假 dsh 源（`lib/bin.js` 直接抛错）+ 已有旧运行时目标目录：

```text
selftest fixture ready
来源 dsh：…\build\selftest-src\dsh（0.0.1）
1/4 复制 node.exe …
2/4 复制 dsh 整包（2 个文件，0.0 MB）…
3/4 校验临时运行时 …
[FAIL] 临时运行时校验失败：boot_version: exit 1；…
SELFTEST_EXIT=1
=== dest still old? ===
marker.txt                ← 旧运行时目录原样保留
=== leftover .selftest-dest* dirs (none = ok) ===
（无）
```

即：校验失败 → 临时目录被删、旧目录未被触碰、退出码 1、错误写 stderr。

---

## 9. 体积估算

| 组件 | 文件数 | 大小 |
| --- | --- | --- |
| `node.exe` | 1 | 89.2 MB |
| `dsh/`（lib + node_modules + 文档） | 62,541 | 700.2 MB |
| `VERSION.json` | 1 | 202 B |
| **合计** | **62,543** | **789.4 MB**（827,762,092 B） |

- 客户机磁盘：预留 **≈0.9 GB** 给运行时；另外 `state/`（`orchestrator.sqlite` + backups）与
  `DSH_HOME/profiles` 单独增长（本机现有 state 库约 0.3 MB，WAL 峰值几 MB）。
- 未测压缩包体积（zip/7z 未实测，不编造数字）；分发时若压缩，解压后仍需上面的磁盘量。
- `dsh/node_modules` 占 700.1 MB，是 npm 包的真实体积（含多平台预编译），
  本次不做裁剪——裁剪会破坏“整包 + 相对解析”的可移植性。

---

## 10. 未实现 / 已知限制

1. **无代码签名**：只有 SHA256 登记，哈希清单本身无签名保护（见 §7）。
2. **真实离线推理不存在**：模型调用必须联网；离线只覆盖运行时启动/profile/配置。
3. **领域 bundle 未随包分发**：`dsh-superagent` 仍要 `dsh plugin add`（pnpm，可能联网），
   便携包不解决它；Q5 的离线检查也只覆盖 dsh 自身。
4. **node.exe 无法裁剪**：89.2 MB 是官方二进制；未做 Single Executable Application / pkg 打包。
5. **平台限定**：便携 `node.exe` 是 win32-x64；`node_modules` 里其它平台预编译文件随包但不会被用。
6. **Python 侧仍需系统 Python 3.14**：本交付只便携化 Node/dsh，Python 后端未打包
   （若客户机没 Python，需要另做 Python 嵌入版或安装包）。
7. **升级只回滚状态库**：二进制回滚依赖打包脚本的原子性（失败不动旧目录）；
   升级前想保留旧版二进制，请手动复制 `build/agent-runtime`。
8. **备份不覆盖 profile / 凭据**：只备份 `orchestrator.sqlite`；
   `DSH_HOME`、`~/.dsh/.credentials.yaml` 不在备份/回滚范围。
9. **单实例假设**：并发构建（两个进程同时 `--force`）或并发升级没有加锁；
   脚本会清理同名 `.tmp-*`/`.old-*`，因此**不要同时跑两个打包进程**。
10. **升级不自动停运行时**：需要先 `manager.stop()`；忘了停会因文件占用失败，
    但状态库会自动回滚、不会丢数据。
11. **路径深度**：便携树内最长相对路径约 237 字符（源树最长 240）；客户机安装目录过深
    可能触发 Windows 260 字符限制，本次未实测超长路径场景。
12. **`upgrade` 默认命令依赖仓库脚本路径**：客户机部署时若 `scripts/build_agent_runtime.py`
    不在 `<repo>/scripts/`，需用 `command=` 显式传入替换命令。
