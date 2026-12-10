# LIMIT_PRICE — 涨跌停派生链（2026-10-25）

> **解决什么**：回测一直用收盘价撮合、没有过滤涨跌停，导致"买在涨停板""卖在跌停板"这类
> 不可能成交的交易被算进去，结论**系统性偏乐观**（`stock-ml/AGENTS.md` 把这条列为已知风险）。
> 本派生链给出**每一只票每一天的涨跌停金额与是否触板**，让回测能按真实可成交性判单。
>
> 依赖链：`notices.db`（公告）→ `st_history`（主板 ST 区间）→ `limit_event`（触板事件）。

---

## 1. 幅度规则

| 板块 | 代码前缀 | 正常 | **ST/*ST** |
|---|---|---|---|
| 主板 | 600/601/603/605/000/001/002/003 | ±10% | **±5%** |
| 创业板 | 300/301/302 | ±20% | ±20%（不变） |
| 科创板 | 688/689 | ±20% | ±20%（不变） |
| 北交所 | 920/430/830/870 | ±30% | ±30%（不变） |

**只有"主板 + ST"这一条会改变幅度** —— 所以整条链只需要还原"哪些主板票在哪些时间段是 ST"。

价格公式：`limit = round2(prev_close × (1 ± rate))`，四舍五入到分（半进）。
新股上市初期（科创/创业前 5 日）无涨跌幅限制 → 不产生触板事件（自然漏掉，不是错误）。

---

## 2. 数据源：为什么用公告

`notices.db` 的 528 万条公告里，**标题的名称前缀是"发布当时"的股票简称**：

```
*ST国华:关于公司股票交易被实施退市风险警示暨股票停牌的公告
ST西王:关于公司股票交易被实施其他风险警示的进展公告
国华网安:关于公司股票交易被实施退市风险警示暨股票停牌的公告   ← 当时的名字还没 ST
```

所以按 code + 时间排序，就能观察到简称的 ST 状态变化；再用
"被实施/撤销风险警示" 这类**事件标题**校正起止日（排除 进展/提示/可能/申请/叠加 等噪声）。

> 注意：`notices.name` 列**不可用** —— 它是回填成最新简称的（实测 7,970 个 code 里
> 7,963 个只有 1 个 name）。必须从**标题前缀**取历史简称。

---

## 3. 产物表（都在 `data/kline.db`）

### `st_history(code, start_date, end_date, source, n_obs)`
主板 ST 区间；`end_date='99999999'` 表示至今。`source` = `notices` / `current_name` / `+delisted_clamped`。

实测：2,185 个区间 / 672 只 code；当前 ST 153 只，与名录当前主板 ST **149 只交集 = 149/149（100%）**。

### `limit_event(code, date, dir, rate, limit_price, prev_close, open_hit, high_hit, close_hit, exact_hit)`
**只存触及过涨/跌停的股票日**（全市场约 1.5% 的行），所以表小（277,488 行 ≈ 30MB）。

| 列 | 含义 |
|---|---|
| `dir` | `up` / `down` |
| `rate` | 当日适用幅度（0.05/0.10/0.20/0.30） |
| `limit_price` | 涨（跌）停价（qfq 口径） |
| `prev_close` | 前收盘（qfq） |
| `open_hit` | 开盘即封（**回测里这种不能买入/卖出**） |
| `high_hit` | 盘中触及过 |
| `close_hit` | 收盘封板 |
| `exact_hit` | 与"2 位小数精确等于限价"严格一致（旧口径，保留做对照） |

分布：0.10 → 213,838 · **0.05(ST) → 47,179** · 0.20 → 15,079 · 0.30 → 1,392。

---

## 4. 实现要点：为什么判定用"收益率 + 容差"而不是"价格精确相等"

`kline` 是全库前复权（qfq，基准=最新）。交易所的限价是对**未复权前收盘**四舍五入到分，
而 qfq 序列里价格被累计复权因子 `f` 缩放；越早的年份 `f` 越小，1 分钱的舍入误差在 qfq 空间
被放大约 `1/f` 倍。**直接比较 `high == round(pc×1.1, 2)` 会大量漏判**（实测漏 20%）。

正确做法：
```
涨停日 ⇔ (high/prev_close - 1) >= rate - 0.005/prev_close
跌停日 ⇔ (low /prev_close - 1) <= -rate + 0.005/prev_close
```
- 容差 `0.005/prev_close` = 半个最小价格单位换算到收益率；
- 而且涨跌停本身就是"当日收益率上限"，收益率**不可能超过**它 → 单边判断不会因容差过度误判。

效果（vs 东财 `market_daily`）：

| 口径 | 相关性 | 平均绝对差 |
|---|---|---|
| 前缀规则 + 价格精确相等（无 ST） | 0.540 | — |
| 前缀规则 + ST 5% + 价格精确相等 | 0.962 | 13.0 |
| **前缀规则 + ST 5% + 收益率容差** | **0.975** | **6.4** |

近 10 个交易日与东财几乎逐日吻合：10-19 53/53、10-21 57/57、10-22 32/32、10-23 81/83。

剩余偏差（约 −5.7 只/日）：东财统计口径含部分新股/退市整理期/北交所差异；
且参考列 `market_daily.lu_count` 自身在 **47 个交易日（2016 起）为 0**（漏统计）。

---

## 5. 怎么用

### Python（推荐）
```python
import sqlite3
from backend.limit_price import load_events, annotate, is_limit, limit_prices, rate_of

con = sqlite3.connect('data/kline.db')
ev = load_events(con, start='20260101', end='20261023')   # DataFrame
df = annotate(trades_df, con)   # 加 is_limit_up / is_limit_down / is_limit_up_open 三列

# 回测判单示例：次日开盘买入，若开盘即涨停则买不到
bad = df['is_limit_up_open']
df.loc[bad, 'fillable'] = False

is_limit(con, '600519', '20261023', 'up', mode='close')   # False
limit_prices(10.00, rate_of('600519', is_st=True))        # (10.5, 9.5)
```

### SQL
```sql
-- 某日所有收盘涨停 + 开盘即封（不可买）
SELECT code, open_hit FROM limit_event
WHERE date='20261023' AND dir='up' AND close_hit=1;

-- 某票区间内的触板次数
SELECT date, dir, rate, limit_price, close_hit FROM limit_event
WHERE code='600519' AND date BETWEEN '20260101' AND '20261023';
```

---

## 6. 局限（必须知道）

1. **2016 年之前没有 ST 历史**（公告库从 2016-01-01 起）→ 2016 前的回测请只按板块规则用，
   或把 ST 一律当 5%（会低估 10% 票的触板）。
2. **除权日的 qfq 收益率不等于真实收益率**：当天限价判定可能偏差。这类日只有每只票每年 1~2 天，
   且极少同时触板；已知局限，不修。
3. **退市整理期**（10%/20%，无 ST 折价）按普通规则处理，不单独建模。
4. **新股上市初期无涨跌幅限制** → 不产生事件，属正确行为。
5. `st_history` 的起止日是**公告日近似**，不是交易所生效日，通常差 1 个交易日。
6. 派生表是**幂等重建**的：`derive_limit_events.py` 会 `DROP` 后重算，不要手工往里加数据。

---

## 7. 运维

| 任务 | 时间 | 做什么 |
|---|---|---|
| `StockClassroom-DeriveDaily` | 每日 20:50 | `derive_daily.bat` → 当年 `limit_event` 增量重建（~10s）|
| `StockClassroom-DeriveWeekly` | 周五 20:30 | `derive_weekly.bat` → `st_history` 全量 + `limit_event` 全量（~3-4min）|
| `StockClassroom-DBWeekly` | 周五 21:30 | 周检第 10 段校验派生表 |

重建顺序固定：**kline → st_history → limit_event**。日志在 `data/logs/derive_*.log`。

```powershell
# 手工全量重建
.\.update-venv\Scripts\python.exe scripts\derive_st_history.py --apply
.\.update-venv\Scripts\python.exe scripts\derive_limit_events.py --start 2016 --end 2099
# 只刷当年
.\.update-venv\Scripts\python.exe scripts\derive_limit_events.py --incremental
```
