# P4 报告：交易所交易日历 / 工作台指标同步 / 告警已读与静默

- 日期：2026-11-04
- 背景：P3 之后仍有三处：① 交易日靠"行情有没有落库"，节假日/盘前语义不准；② 模型指标 feed 需要研究流水线手工产出，
  工作台已有的 `run_metric` 没被利用；③ 告警只能看不能清、不能暂时静默。
- 本报告记录落地、真机验收与边界。

---

## 1. 交易所交易日历（`backend/company/calendar.py`）

- 数据源：`data/trade_calendar.json`（8797 个交易日，1990-12-19 ~ 2026-12-31），默认读取；
  `SC_TRADE_CALENDAR` 可覆盖；懒加载一次为 `frozenset[date]` + 有序 tuple，bisect 查询；
- 语义：
  - `is_trading_day`：日历命中且 ≤ today；未来日期 False（与旧语义一致）；
  - `previous/next_trading_day`：基于日历（可跨节假日），边界返回 None；
  - `is_last_trading_day_of_month`：本月最后一个日历交易日（精确）;
  - `trading_days(start,end)`：直接过滤日历；
- 回退：文件缺失/坏 JSON/空数组 → `source='prices'`，旧行情判断（工作日 + kline 有数据）；`fallback_to_prices=False` 时 fail-closed；
- **兼容规则（需知道）**：显式注入 `price_source` 且不传 `calendar_path` 时保持旧行情语义（既有 test_scheduler 依赖）；
  生产路径 `TradingCalendar()` 才是日历优先；要"日历 + 自定义兜底源"需显式 `calendar_path`；
- 边界：日历覆盖范围外 warning 一次并 False；2027 年起日历未续期会整体非交易日（需数据管线/人工年度更新）。

### 真机验收
```
2026-09-30 trading / 2026-10-01 closed（国庆）/ 2026-10-02 closed / 2026-10-31 closed
2026-10-30 trading（且是 10 月最后一个交易日）/ 2026-11-02 trading / 2026-11-04 trading
source=calendar；prev(2026-11-02)=2026-10-30；next(2026-09-30)=2026-10-08（跨国庆）
scheduler --print-due：2026-11-04 gate=ok（不再依赖当天 kline 落库）
```
性能：冷加载 5.46ms（一次）；is_trading_day 2.5µs；prev/next 3µs。

---

## 2. 工作台指标自动同步（`backend/company/model_metrics_source.py`）

- 只读打开 workbench（`SC_WORKBENCH_DB` → `data/workbench.db`），取最近 `max_runs` 个 **succeeded** run；
- `run_metric.name` 归一化（小写/`-`→`_`/去空白/**剥 `strategy.` 前缀**——修掉了首轮 `emitted=0` 的根因）；
- 映射：`ic←ic/ic_mean/rank_ic/ic_ir`、`decay←ic_decay/decay/half_life_decay`、`drift←drift/psi/feature_drift`、
  `live_backtest_gap←live_backtest_gap/gap/live_vs_backtest_gap`；segment 优先 overall/all/空；
- 阈值/方向：`ic` higher_better（<0.02 breach），其余 lower_better（decay>0.20、drift>0.10、gap>0.10 breach）；
- 输出追加到 `model_metrics.jsonl`（P3 消费端同一文件），行带 `id=wb:<run_id>:<metric>`、state、detail；
- **幂等**：状态文件 `<db parent>/model_metrics_sync_state.json`（`SC_MODEL_METRICS_STATE` 覆盖，原子写），
  按 `feed 路径 + strategy|metric` 记录最近 feed_id/run_id/order；同一 feed 重复同步 `emitted=0`；
- 调度：close phase 在 `model_check` 之前加 `model_sync`；CLI `--sync-model-metrics [--workbench-db]`；
- 失败（workbench 缺失/坏行/非数字）不抛，只计数。

### 真机验收
```
fixture workbench：2 succeeded run（S-REV 2026-11-03 / S-MOM 2026-11-04）+ 1 failed（被排除）
首次同步：model_sync: runs=2 emitted=4 skipped=0
  → S-REV ic 0.008 breach / decay 0.35 breach；S-MOM ic 0.05 recovered / decay 0.12 recovered
追加到 dev feed 后 --check-models：read=3 emitted=2 skipped=2（S-REV 未恶化跳过，S-MOM recovered 发事件）
同一 feed 第三次同步：emitted=0 skipped=4（幂等）
```

---

## 3. 告警已读 / 静默（`backend/company/alerts.py` + company API + 驾驶舱）

### 3.1 已读
`POST /api/company/alerts/read`（桌面通道）：body `{ids?, all?}`；只标记 `kind=="company"`；
`ids` 缺省/null 或 `all:true` → 全部 company 未读；`ids:[]` 不动作；
无目标时绝不调用 `notify.mark_read([])`（避免把 job/daily 全标已读）；返回 `{marked, unread}`。

### 3.2 静默
`POST /api/company/alerts/silence`（桌面通道）：body `{minutes: 1..10080, codes?}`，0/负数=取消；
`GET /api/company/alerts/silence` 只读状态；
文件 `<repo>/data/company_alert_silence.json`（`SC_COMPANY_ALERT_SILENCE` 覆盖），
原子写 + 进程级 2s 缓存；`alerts.emit` 静默中返回 `{ok:true,silenced:true}` 且不写通知；
坏文件 fail-open（不会永久吞告警）；codes 精确限定；过期自动失效。

### 3.3 驾驶舱
- 页级告警条静默时弱化 + 「已静默至 HH:mm」徽标；KPI 未读告警 hint 同步；
- 设置页「自动化与告警」：全部已读、逐条已读、静默 1 小时/取消静默、静默状态徽标。

### 真机验收
```
POST alerts/read 无桌面通道 → 400；带通道 {all:true} → {marked:12, unread:0}
POST silence {minutes:60} → active=true until=04:40:00
静默中 alerts.emit(error/SCHEDULE_FAILED) → {"ok":true,"silenced":true}；告警条数 12→12（未写入）
POST silence {minutes:0} → active=false；再 emit(SCHEDULE_PARTIAL) → 写入 unread=1
最后全部已读清理 → unread=0
```

---

## 4. 测试

| 套件 | 结果 |
|---|---|
| backend/company：company 52 + q4 37 + bootstrap 8 + scheduler 43 + p1 44 + first_run 39 + p3 43 + **calendar 34** + **model_sync 36** | **336 OK** |
| backend/api：company 53 + p1 11 + p2 27 + **p4 30** | **121 OK** |
| backend/agent_runtime | 148 OK |
| backend/mcp_server | 49 OK |
| web `npm run build` | vue-tsc 0 错误，vite 成功 |

---

## 5. 剩余边界

1. 日历兼容规则：显式注入 price_source 时仍是行情语义（既有测试约束）；2027 年日历需年度更新；
2. 日历模式下 close/pre_open 不再等 kline 落库：数据晚到会 partial 且当天不自动重试（需 --force），建议 cadence 排在数据管线之后；
3. 模型同步只消费 workbench 已算好的指标；`live_backtest_gap` 需要外部产出，未自动从实盘/回测对比计算；
4. 模型同步状态文件按 feed 路径隔离（换 feed 会重新同步一次，这是有意的）；workbench 指标名约定变化需改映射；
5. 告警静默设置未进公司库审计链；UI 只有 1 小时/取消两档（API 支持自定义分钟/codes）；
6. 静默不清空/不隐藏已有未读（有意）；
7. 驾驶舱新交互仅构建级验收，需实际点看。

---

## 6. 文件索引

- 后端：`backend/company/{calendar.py,model_metrics_source.py,alerts.py,tests/test_calendar.py,tests/test_model_sync.py,README.md}`、
  `backend/api/blueprints/company.py`、`backend/api/tests/test_p4_api.py`
- 前端：`web/src/{api/company.ts,views/Company.vue,views/company/{SettingsTab.vue,shared.ts,company.css}}`
