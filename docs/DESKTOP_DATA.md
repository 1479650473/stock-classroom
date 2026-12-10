# 桌面数据客户端（通达信 / 同花顺）实测记录（2026-11-06）

用户要求"试试数据相关的桌面端"（REA 的真正强项）。机器上确实装了：

| 软件 | 位置 | 形态 |
|---|---|---|
| 通达信金融终端 | `E:\software\gp\ths\TdxW.exe`（15.1 MB）| 原生 C++ + CEF（`chrome/libcef.dll` 115 MB）|
| 同花顺 | `E:\software\gp\ths\同花顺\hexin.exe`（15.9 MB）| 原生 C++ + CEF（`libcef.dll` 47 MB、`cef84` 103 MB）|
| 同花顺远航版 | `E:\software\tonghuashun\同花顺远航版\bin\hexinlauncher.exe` | CefSharp/.NET（`libcef.dll` 132 MB）|

## REA 实测结果

| 操作 | 结果 |
|---|---|
| `rea inspect-artifact TdxW.exe` | ✅ 识别 PE、sha256、15,795,632 bytes；`node_count=1`（无嵌套归档）|
| `rea inspect-sqlite-database 同花顺远航版...\stocknameV2.db` | ✅ SQLite 3.53.4、12.3 MB、2 表（`tablestock` / `tablestockver`）、编码 UTF-8 |
| `rea analyze 同花顺\jsinject`（CEF 前端注入脚本）| ✅ 2 个 JS、15,069 AST 节点、26 findings；但 route_inventory 里 0 条路由、0 个 IPC channel —— 因为 jsinject 只是注入片段，不是完整应用 |
| `rea inspect-artifact 同花顺目录`（目录）| ❌ 需传文件或 ASAR；目录要用 `analyze` |
| 原生反编译（hexin.exe / TdxW.exe 函数级）| ❌ **不可用**：Ghidra 未配置（`GHIDRA_INSTALL_DIR` 未设、环境 Java 8 而 Ghidra 12.1 要 Java 17+）、Hopper 不支持 Windows、IDA 未配置 |

**结论**：REA 在本机对桌面端的可用能力 = 归档/PE 清点 + SQLite 读取 + 前端 JS 静态分析；
**原生代码反编译需要先装 Ghidra（约 500 MB + Java 17）**，否则只能做"外围侦察"。

## 客户端本地数据盘点（这才是数据层面的关键）

| 位置 | 内容 | 规模 |
|---|---|---|
| `同花顺\history\shase\day\*.day`、`sznse\day`、`newindx\day` | 同花顺**自定义 `hd1.0` 格式**（文件头 ASCII "hd1.0"，非通达信 .day）| 仅 ~20 个文件 / 0.6 MB |
| `同花顺\realtime\{shase,sznse,hk}\stocknow.dat` | 实时行情快照缓存（二进制）| 13.6~18.9 MB |
| `T0002\hq_cache\ds_stk.dat` | 通达信行情缓存 | 8.5 MB |
| `同花顺\T0002\` / `history\cache` | 配置与缓存 | 零碎 |
| 通达信 `vipdoc\{sh,sz,bj}` | 目录存在，但 **没有 .day/.lc5/.lc1 文件** | 0 |

**关键发现**：
1. **客户端本地没有批量历史数据**——历史行情都是云端按需拉取的（同花顺 history 只有 20 个 `hd1.0` 文件；
   通达信 vipdoc 是空的），**所以逆向客户端拿不到"批量分钟线/全历史"**，这条路对补我们的分钟线缺口无效。
2. 同花顺 `.day` 用自定义 `hd1.0` 头格式；**如果要解析，得先逆向格式**（REA + Ghidra 可做，但收益很低：只有 20 个文件）。
3. 本地最有价值的是 `realtime\*.dat` 实时快照（19 MB）和 `stocknameV2.db` 名称表——前者我们有 akshare 实时源，后者我们已有股票名录。

## 建议

1. **不要投入逆向第三方数据终端**：① 本地没有批量数据；② 云端数据是授权/付费的，逆向绕过违反 ToS 和法律边界。
2. REA 的正确用法（如果还要用）：分析**自有或已授权**的客户端；或分析客户端**前端 JS（CEF 页面）**找公开接口——
   同花顺的 CEF 前端 `同花顺\html`（13.5 MB）值得单独试一次，但需要限制超时。
3. 想补分钟线：继续走公开/授权源（baostock 已有部分、同花顺官方 API 不提供分钟、可考虑付费源），
   不要指望终端本地缓存。

## CEF 前端静态分析（2026-11-06，REA + UTF-8 转码）

同花顺 `html` 目录（266 个 JS / 6.0 MB）用 REA 做了两轮静态分析：

| 轮次 | 结果 |
|---|---|
| 直接分析（原目录）| 1,020 文件 / 62 JS 解析 / 210,752 AST / 1,483 findings；**640 个文件非 UTF-8**（GBK）导致大量跳过 |
| 先 GBK→UTF-8 转码再分析 | 651 个文件转码 + 437 个原样复制 → 1,088 个文件 / 7.5 MB；1,015 相关文件 / 47 JS 解析 / 60,142 AST / **305 findings**；**route_inventory: routes = 0** |

**为什么 routes = 0**：同花顺客户端的业务数据不走普通 REST 路由，而是 **CEF 桥接（`cefApi.min.js`、`clientInterface.js`）+ 自定义协议/IPC**；
JS 层只能看到桥接调用与 CDN 资源地址。**真实请求、加密、协议在原生层 → 需要 Ghidra。**

抓到的 URL 线索（13 条中值得记的）：

- `https://zywdcc.10jqka.com.cn/capitalinfo/accountAnalysis/getAnalysis`（账户资金分析类接口）
- `http://s.thsi.cn/js/...`（CDN 静态资源，含 cefapi 1.0/1.3）
- `http://www.10jqka.com.cn/udata/?`（埋点）

## Ghidra 安装进展（2026-11-06，未完成）

- 环境已就绪：**JDK 21**（`D:\software\jdk-21`，Temurin 21.0.12）、JDK 17 均在；REA 要求 Ghidra 12.1.x
- Ghidra 12.1.4 zip **已下载 366.7 / 543 MB**（`D:\小光工作区-临时文件\ghidra_12.1.4.zip`，`curl -C -` 可续传）
- 网络：github 直连/代理均限速 0.1~1 MB/s，剩余约 176 MB，预计还需 10~30 分钟

**下次继续（4 步）**：

```powershell
# 1) 续传并解压
curl.exe -L -C - -o "D:\小光工作区-临时文件\ghidra_12.1.4.zip" `
  "https://github.com/NationalSecurityAgency/ghidra/releases/download/Ghidra_12.1.4_build/ghidra_12.1.4_PUBLIC_20260921.zip"
tar.exe -xf "D:\小光工作区-临时文件\ghidra_12.1.4.zip" -C "D:\software"

# 2) 设置环境（Ghidra 12.1 需要 JDK 21）
$env:JAVA_HOME = 'D:\software\jdk-21'
$env:GHIDRA_INSTALL_DIR = 'D:\software\ghidra_12.1.4_PUBLIC'

# 3) 确认 REA 看到 Ghidra
npx rea-agents capabilities --format json   # 找 analysis_provider 里 ghidra available=true

# 4) 先用小 DLL 验证链路（269 KB 的数据解析库）
npx rea-agents analyze 'E:\software\gp	hs\TDataParse.dll' --format json
# 再用 16 MB 的 hexin.exe（Ghidra 自动分析可能 10+ 分钟，先小后大）
```

## Ghidra 安装完成 + 原生分析结果（2026-11-06 凌晨）

**安装**：Ghidra **12.1.4** → `D:\software\ghidra_12.1.4_PUBLIC`（0.84 GB），JDK **21**（`D:\software\jdk-21`，Temurin 21.0.12）。
下载环节：curl 直连/代理都被限速到 0.1~1 MB/s；改用 **Windows BITS**（`Start-BitsTransfer`）
**543 MB 只用 100 秒（≈5.4 MB/s）**。REA `capabilities` 已确认 `ghidra: status=available, provider_version=12.1.4`。

环境变量（建议 `setx` 固化）：

```powershell
JAVA_HOME=D:\software\jdk-21
GHIDRA_INSTALL_DIR=D:\software\ghidra_12.1.4_PUBLIC
```

**原生分析结果**（REA + Ghidra，`rea analyze <file> --format json`）：

| 目标 | 大小 | 函数数 | 字符串数 | 备注 |
|---|---|---|---|---|
| `TDataParse.dll`（同花顺数据解析库）| 269 KB | **821** | 577 | x64，PDB `TDataParse.pdb`（符号未加载）|
| `hexin.exe`（同花顺主程序，原版）| 15.9 MB | 56 | 252 | **UPX 加壳**（`UPX0` 30 MB / `UPX1` 16.5 MB），只能看到壳 |
| `hexin.exe`（UPX 脱壳后）| **43.4 MB** | 待补 | 待补 | `upx 5.3.0 -d` 成功，正在/已经分析 |
| `tc.dll`（同花顺主引擎）| 5.3 MB | **20,439** | 11,134 | x86，image_base 0x10000000 |
| `taapi.dll`（公式/指标 API）| 4.4 MB | **15,830** | 10,708 | x86 |

**脱壳**：`upx 5.3.0`（GitHub release，BITS 下载 0.66 MB）→ `upx -d hexin_packed.exe -o hexin_unpacked.exe`，
15.88 MB → 43.37 MB，exit 0。

**工具链体验**：
- REA 每次 Ghidra 查询都会重新 import（不缓存分析结果）：TDataParse ≈47~57s、taapi.dll ≈231s、tc.dll ≈292s；
  大文件（hexin 脱壳后 43 MB）预计更久，需后台跑。
- `rea search <file> --kind strings --pattern ...` 可做字符串检索（每次仍要 import）；TDataParse.dll 里
  `hd1` / `.day` 均 0 命中 → 同花顺本地行情格式解析不在这个 DLL。
- 快照（`--snapshot`）保存的是证据，不是可复用分析缓存。

**边界**：以上只用于理解客户端结构与数据格式，不用于绕过第三方终端的授权/付费限制。

### tc.dll 字符串分析（10,838 条，2026-11-06）

用 `rea search tc.dll --kind strings --mode regex --pattern=.` 拉全量字符串后本地筛选：

- **URL 命中 11 条，全部是客户端内部伪协议**：`http://notesystem.tdxv6/...`、`http://www.treeid/...`、
  `<RichFormat link="http://notesystem.tdxv6/redirect?id=basic.ExitAppEx...">` —— 不是真实网络接口；
- **传输层**：`zlib` 压缩（`bio_zlib_read/write/inflate/deflate`）+ **SSL/TLS** 代码字符串
  （`CTcCliModel::_ExecSSLRequest`、`_PreSSLRequest`、SSLv3/TLS read/write）→ 数据走**自有 TLS 二进制协议**；
- **交易指令格式**：`JY|LoginJY|LoginJY|CMD|{"QSID":"%d","KHH":"%s","HostType":"%d"}` 这类
  `JY|<命令>|CMD|{JSON}` 字符串（JY=交易、KHH=客户号），以及 `ICmdUISite`/`CJson`/`WM_DDE_REQUEST`。

**结论**：同花顺客户端**没有可通过静态分析直接拿到的公开 REST 接口**——数据走自定义 TLS 二进制协议，
要提取只能逆向协议+解密，既超出本次范围，也涉及授权边界，**不建议继续**。

### hexin.exe 脱壳分析状态（未完成）

- 脱壳后 43.4 MB，Ghidra 默认 330s 超时；调到 30 分钟仍超时（provider_timeout，非 OOM）；
- 已禁用两个最耗时的分析器（`REA_GHIDRA_DISABLED_ANALYZERS="Decompiler Parameter ID,Aggressive Instruction Finder"`）
  并设 60 分钟上限重跑，截至 2026-11-06 02:45 仍在运行（java 约 1.1 GB 内存 / 1,200 CPU 秒）；
- 经验：40 MB 级 C++ 客户端 Ghidra 自动分析可能需要 30~60 分钟以上，建议夜间跑或只对关键 DLL 做定向分析。



## 重大发现：hexin.exe 脱壳成功，提取到 540 个同花顺客户端接口（2026-11-06 03:30）

禁用两个最耗时分析器（`Decompiler Parameter ID`、`Aggressive Instruction Finder`）+ `REA_GHIDRA_STARTUP_TIMEOUT_MS=3600000`
后，脱壳版 hexin.exe 分析**成功**（耗时 2,647 秒）：

```
image_base 0x400000 | 7 个段 | .text 25.79 MB
函数 264,708 个 | 字符串 43,408 条
```

直接对脱壳 exe 提取字符串后又拿到 **590 个 URL（10jqka.com.cn 540 个）**，其中一批**免登录可访问的 JSON 接口**
已实测可用（人气榜、基金持仓、概念总表、龙虎榜、连板/涨停历史、F10 摘要、ETF 映射、市场事件等）。

**详见 [`THS_CLIENT_API.md`](THS_CLIENT_API.md)**（含接口清单、实测结果、合规提示）。
一句话结论：**桌面端确实"拆得出数据"，但这些是未公开的客户端内部接口，只适合个人研究，不适合做生产数据源。**

## 命令备忘

```bash
# 原生二进制清点（无需 Ghidra）
npx rea-agents inspect-artifact <exe路径> --format json

# 本地 SQLite 结构
npx rea-agents inspect-sqlite-database <db路径> --format json

# 前端 JS 分析（目录）
npx rea-agents analyze <js目录> --format json
```
