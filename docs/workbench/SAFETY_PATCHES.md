# 安全缺陷处置记录

- 日期：2026-11-03
- 背景：P0 调查发现 3 个"会造成重复副作用"的缺陷（见 `P0_ENTRY_MAP.md` §7.3）。
- 原则：**只对不改变业务语义的纯 bug 直接修**；涉及实盘调度语义的，先出补丁方案、等人审。

---

## 已修复 ✅

### F1 · `agent/jobs.py:144` 把 SQL 函数当参数值

**缺陷**
```python
_set_status(job_id, "running", started_at="datetime('now','localtime')")
```
`_set_status` 内部是 `UPDATE agent_jobs SET started_at=?`，于是该列存的是**字面量文本**
`datetime('now','localtime')`，而不是时间 → 所有 Agent 任务的耗时统计不可用、排序错乱。

**修复**（已提交）
```python
_set_status(job_id, "running", started_at=time.strftime("%Y-%m-%d %H:%M:%S"))
```
格式与 `finished_at`（SQL 侧 `datetime('now','localtime')` 输出）一致。

**回归测试**：`backend/workbench/tests/test_agent_fix.py`
- 真跑 `submit_job`（stub runner）→ 断言 `started_at` 是真实时间戳、不含 `datetime(`、
  `finished_at >= started_at`；失败任务同样记录时间戳与 error。

**风险**：极低。只改写入值，不改状态机、不改并发、不改 API。

---

## 待审补丁 ⬜（涉及实盘调度语义，需人确认）

### P1 · `scheduler_bp` marker 覆盖写 → 同日二次触发

**缺陷**（`backend/api/blueprints/scheduler_bp.py`）
- `:143` 收尾 `_write_marker(report)` **整体覆盖** marker，把 `last_run / last_status / run_manual` 抹掉；
- `:183` 去重条件 `marker.get("last_run","").startswith(today) and not marker.get("run_manual")`；
- `:194` `m["run_manual"] = True` 恒写 → 首次手动跑后，当日去重**永久失效**。
- 叠加 20 分钟轮询 × 30 分钟窗口 → 存在**同交易日二次触发**结构缺陷。

**最小补丁（建议）**
```python
# 1) marker 只追加不覆盖
def _write_marker(patch: dict) -> None:
    cur = _read_marker()
    cur.update({k: v for k, v in patch.items() if v is not None})
    cur["history"] = (cur.get("history") or [])[-49:] + [{
        "at": now_str(), "job_id": patch.get("job_id"),
        "status": patch.get("last_status"), "manual": bool(patch.get("run_manual")),
    }]
    atomic_write(_MARKER_PATH, cur)

# 2) 去重键改为 (job, trade_date, slot)
key = f"{job}:{trade_date}:{slot}"
if key in _read_marker().get("done_keys", []): return skipped
# 3) run_manual 只记录"本次是手动"，不作为"当日已跑"的否定条件
```
**验收**：同一交易日重复触发 10 次 → 只执行 1 次（`done_keys` 命中 9 次）；
手动触发不污染自动触发的去重；重启后 marker 仍保留 `last_run/job_id`。

**为何不本轮改**：需要先确认业务语义——"手动触发是否允许覆盖当日自动运行"、
"slot 怎么定义（早/中/晚）"必须由人定，否则改错会让每日更新漏跑。

---

### P2 · `/api/trader/run` 默认 `force=True` 且无租约 → 并发双下单

**缺陷**
- `backend/api/blueprints/trader.py:248`：`force=bool((payload or {}).get("force", True))`
  → 默认强制新建，绕过去重；
- 无 lease/owner → 两个请求可同时进入同一 profile 的同交易日决策；
- `trader/daily.py:70-73` 恢复逻辑为"不是 done 就重跑"，无断点，
  已成交委托/已写记忆不回滚 → **重复下单**。

**最小补丁（建议，按顺序）**
1. `force` 默认改 `False`（显式覆盖需传 `force=true`），并把该参数写入审计；
2. 加租约表 `trader_lease(profile_id, trade_date) PRIMARY KEY` + `owner/expire_at`，
   执行前 `INSERT OR FAIL`，失败返回 409「已有执行者」；
3. 下单前**幂等预检**：查当日该 profile 是否已有 `executions`/委托，有则跳过并记 `skipped_idempotent`；
4. 把"不可重入"步骤（下单/写记忆/纪律变更）加 step checkpoint，恢复时**复用结果**而非重跑。

**验收**：并发 2 个请求 → 1 个执行、1 个 409；kill 后重启 → 不重复下单；
同一交易日重复调用 → 第二次直接返回既有结果。

**为何不本轮改**：这是**实盘下单路径**，且 `trader` 当前在配置层是停用状态
（`OPS_HANDOVER.md:306`、`update_daily.py:726-731`）。按 P0 计划的红线（P4 前不动执行域），
必须先由人确认"是否允许取消 force 默认值"，再做影子验证。

---

## 汇总

| 项 | 状态 | 测试 | 风险 |
|---|---|---|---|
| F1 jobs.started_at 字面量 | ✅ 已修 | 2 项回归测试 | 极低 |
| P1 scheduler marker 覆盖 | ⬜ 已出补丁方案 | 设计：重复触发 10 次只执行 1 次 | 中（改错会漏跑每日更新） |
| P2 trader force/租约 | ⬜ 已出补丁方案 | 设计：并发 2 请求 1 执行；重启不重复下单 | 高（实盘下单） |
