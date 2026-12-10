# DATA_FRESHNESS — 数据新鲜度与完整性台账

> 任务：task-9（2026-11-08，deadline 11-12）
> 范围：只读 `stock-ml` 主库；本轮只在 `stock-classroom` 内改动。
> 权威基准：**`kline.db:trade_day`（`is_good=1`）的最后交易日**，不依赖各表自己的 `MAX(date)`。
> 断言工具：`python scripts/check_freshness.py`（退出码 0=通过 / 1=有 FAIL）

---

## 0. 当前状态（2026-11-08 00:5x 实测）

| 项 | 值 |
|---|---|
| 权威最后交易日 | **20261106** |
| 断言窗口 | 20261026 ~ 20261106（10 个交易日） |
| `check_freshness.py` | **FAIL=1 / WARN=1**（chip 修复中 + north_flow 源停发） |

---

## 1. 各表最新日期与窗口完整率

| 表 | 最新日期 | 最新日行数 | 窗口完整率 | 判定 |
|---|---|---|---|---|
| `kline_2026` | 20261106 | 5537 | 10/10 | ✅ 权威基准 |
| `fund_flow_daily` | **20261106** | 5196 | 10/10 | ✅（本轮补 9 只） |
| `market_daily` | **20261106** | 5537 | 10/10 | ✅（本轮全量重建修复） |
| `limit_up` | 20261106 | 32 | 10/10 | ✅ |
| `lhb_daily` | 20261106 | 79 | 10/10 | ✅（T+1） |
| `margin_daily` | **20261105** | 4119 | 10/10 | ✅（T+1 宽限；11-06 深交所未发布） |
| `industry_pe` | 20261106 | 120 | 10/10 | ✅ |
| `board_daily` | 20261106 | 465 | 10/10 | ✅ |
| `chip_distribution` | 20261106 | 4208 | 8/10 | ❌ 11-05/11-06 覆盖 4207/4208（常态 5189，缺 ~19%）→ 修复中 |
| `etf_daily` | 20261106 | 1669 | 10/10 | ✅ |
| `north_flow` | 20261106 | 1 | 10/10 | ⚠️ `net_flow` 全 NULL（源已停发） |
| `high_low` | 20261106 | 1 | 10/10 | ✅ |
| `notices`(notices.db) | 20261106 | 1005 | 10/10 | ✅ |
| `fundamental`(fundamental.db) | **2026-11-06** | 1328 | 轮换型 | ✅ 32% code 陈旧 >5 交易日（阈值 60%） |

> 说明：`market_daily`/`north_flow`/`high_low` 是「每日 1 行」型（聚合值），行数固定为 1 是正常的。

---

## 2. 对 11-06 周报中三项「已确认问题」的复核结论

> 结论：**三项的前提都需要修正** —— 其中两项已在这一个月内被别的机制修好，一项的描述不准确。
> 这本身是重要发现：**只看历史周报会误判**，必须现场实测。

### 2.1 `fund_flow_daily` 11-05/11-06 是否仍 0 行 → **不是，已经是满的**
```
20261104: 5196   20261105: 5196   20261106: 5196
```
- 周报的「11-05/11-06 均 0 行」在 11-08 实测**不成立**（后被 fill 机制补上）。
- 但 `--stale` 复核仍找出 **9 只落后个股**（000004/000016/002808 等），**已补齐**。
- 风险仍在：`update_daily` 的 ⑬ 步若因管线被杀而整段缺失，**原来的 fill 链路（`repair_day`）不补资金流** → 本轮已把 `fill_fund_flow_missing.py --stale` **接入 `tail_refresh.py`**（见 §4）。

### 2.2 `market_daily` 10-31 后未更新 → **描述不准确，但确有真问题**
- 10-31 **不是交易日**（`trade_day` 无该日；10-30 周五 → 11-02 周一），所以「10-31 后未更新」不成立。
- **真问题**：`market_daily` 有 **1329 行**「`total_count<1000` 或 `lu/ld=0`」的**坏行**，
  集中在 **2026-06-23 ~ 2026-10-30**（如 10-22 只有 `(0,0,2)`、10-30 只有 `(0,0,43)`）。
  成因：那几天的 K 线覆盖率本身就是残缺的，`rebuild_market_daily.py --days N` 按残缺 K 线算出
  个位数家数并写入；而后续 K 线补齐后**没有回算**（每日只回算最近 5 天）。
- **已修**：全量重建（见 §3），10-22~10-30 现在是 `(33,77,5569)` … `(53,121,5571)`，2024 起坏行 **0**。

### 2.3 notices 10-13~16 缺口 → **已不存在**
```
10-12: 205  10-13: 1410  10-14: 1192  10-15: 1163  10-16: 1371  10-19: 352
```
窗口 10/10 完整，无缺口。

### 2.4 11-03 管线被中断（0xC000013A，无 exit 行）→ **根因已修复，但留了脏数据**
- `update_daily_exitcodes.log` 证实：**11-03 / 11-05 / 11-06 三次 run 只有 start、没有 exit**。
- 根因（`scripts/run_update_daily_hidden.vbs` 头部已记录）：任务用 `wscript` 隐藏窗口跑 cmd，
  早期直接跑 bat 时**控制台被关闭/断开 → `STATUS_CONTROL_C_EXIT (0xC000013A)`** 杀掉整条管线
  （10-27、11-03、11-05、11-06 均如此）。该 VBS 包装 **2026-11-07 04:34** 上线，
  **11-07 的 run 已 `exit=0`** ✅。
- **但被那三次中断截断的"后半段步骤"数据没被修复**：`chip_distribution`（11-05/11-06 缺 19%）、
  `fundamental`（11-05 只有 2448、11-06 只有 1328 只 code）—— 本轮已分别修复/记录。

---

## 3. 本轮修复记录（均在 `stock-classroom` 内，不改策略逻辑）

| # | 对象 | 动作 | 结果 / 留痕 |
|---|---|---|---|
| 1 | `market_daily` | **全量重建**（`rebuild_market_daily.py`，非 `--days`） | 8416 行 / 19920401~20261106；**2024 起坏行 1329 → 0**；与备份逐行比对：**8374/8416 完全一致**，差异 42 行正是原先坏行（如 20260623 `(0,0,2)` → `(126,61,5511)`）。**备份留痕**：`market_daily_bak_20261108`（可 `INSERT OR REPLACE` 回滚） |
| 2 | `fund_flow_daily` | `fill_fund_flow_missing.py --stale` 补落后个股 | 9 只补齐（000004/000016/002808…），最新日行数 5196 |
| 3 | `margin_daily` | 修 `update_margin_dates` **完整性门槛** | 11-06 深交所返回 0 行（只拿到沪市 2000 行）→ 旧实现会**照写半份**且报 `ok=1`；新增「低于上一交易日 60% 视为单边缺失 → 拒绝写入 + partial 标记」。实测：`{'ok':0,'rows':0,'partial':1}`，库里**不留半份数据** |
| 4 | `chip_distribution` | `rebuild_chip.py --days 5` | **进行中**（源站限速，见 §5） |
| 5 | fill 链路 | `tail_refresh.py` 新增 **步骤 1.5**：`fill_fund_flow_missing.py --stale --budget 900` | 正常日 0 只秒退；有落后者自动补；rc≠0 时置 `rc=1` 让看门狗/任务可见 |
| 6 | 断言 | 新增 `scripts/check_freshness.py` | 三层断言（日期/表/字段）+ 幽灵日期 + 轮换型表；详见 §4 |

> ⚠️ **过程留痕（我自己的失误）**：修复 `market_daily` 时先用 `--days 130`（增量模式），
> 该模式对**窗口外的历史日用单只股票的部分计数覆盖**，一次破坏了 **176 个日期**。
> 已用备份**完整恢复**（与备份差异 0），再改用**全量重建**（`days=0`，DROP 后从 K 线全量重算）才正确。
> **教训：增量重算型脚本只适合"最近 N 天"，跨窗口修复必须用全量重建。**

---

## 4. 统一覆盖率断言（`scripts/check_freshness.py`）

**为什么不是"只查 MAX(date)"**：11-06 就发生过
「K 线缺 303 只 / ETF 缺 1668 只，但 `MAX(date)=20261106` 仍显示 ✅」；
`market_daily` 也出现过「日期是最新的、家数却是个位数」。所以断言必须三层：

1. **日期**：窗口内每个交易日都必须有数据；最新日期 = 权威交易日回退 `grace` 个交易日（T+1 表给宽限）
2. **表**：当日行数相对上一交易日不得低于 `min_ratio`（如 FF 98%、市场 99%、筹码 95%）
3. **字段**：`market_daily.total_count>=1000`、`lu/ld` 非空、`north_flow.net_flow` 非空（WARN）
4. **幽灵日期**：任何表 `MAX(date) > 权威交易日` 即 FAIL（数据源对未发生交易日会静默回落，
   2026-10-13 已踩过：`limit_up` 被写入 46 行 `20261013`）
5. **轮换型表**（`fundamental`）：按 **code 的 MAX(date) 分布**判断，而不是按当日行数（否则误报）

```bash
python scripts/check_freshness.py                # 人读，exit 1 = 有 FAIL
python scripts/check_freshness.py --json         # 机器可读（供任务/看门狗采集）
python scripts/check_freshness.py --quiet        # 只输出 FAIL/WARN
python scripts/check_freshness.py --strict       # WARN 也算失败（门禁用）
```

---

## 5. 已知缺口 / 未完成项（截至 2026-11-08 00:5x）

| 项 | 状态 | 说明 |
|---|---|---|
| `chip_distribution` 11-05/11-06 | 🔴 源侧阻断，待恢复 | **实测结论**：单只可取（`--codes 600036 --days 2` → ok=1, 8s），但**批量必挂** —— `CHIP_PROCS=6` 与 `=2` 两次都在前若干只后 CPU 归零、无 TCP 连接，stderr 为 `kline fetch failed: No value to decode` / `ConnectionResetError(10054)`。判定为**新浪 K 线源对批量访问的限流/阻断**（不是脚本 bug、不是数据坏）。**未产生半份写入**（仍 4207/4208，无新增行）。→ 按"不硬扛源侧阻断"原则**停止重试**，待源恢复后降速重跑 `rebuild_chip.py --days 3` |
| `margin_daily` 11-06 | ⏸ 等源发布 | 深交所该日返回 0 行；**拒绝写入半份**，等 ⑮ 步/次日重试 |
| `fundamental` 32% code 陈旧 >5 日 | ⚠️ WARN 内 | 轮换周期未走完（11-04~11-06 三天只刷了 3535 只 code）；下一轮管线会继续轮换 |
| `north_flow.net_flow` 520/2784 为 NULL | ⚠️ 源停发 | 该接口已停止发布，非抓取 bug；断言按 WARN 处理，不作 FAIL |
| `market_daily_bak_20261108` 备份表 | 保留 | 修复留痕，确认无误后可删：`DROP TABLE market_daily_bak_20261108` |

---

## 6. 复现命令

```bash
cd D:/小光工作区/projects/stock-classroom
.\.update-venv\Scripts\python.exe scripts\check_freshness.py          # 现状断言
.\.update-venv\Scripts\python.exe scripts\check_freshness.py --json   # 机器可读
.\.update-venv\Scripts\python.exe scripts\rebuild_market_daily.py     # 涨跌停家数全量重算
.\.update-venv\Scripts\python.exe scripts\fill_fund_flow_missing.py --stale --budget 900
```
