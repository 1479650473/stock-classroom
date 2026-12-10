# -*- coding: utf-8 -*-
"""模拟盘可视化 — 读取 stock-ml 项目的 snapshot.json 提供账户数据。

数据源: D:/小光工作区/projects/stock-ml/project/linglai/output/sim/snapshot.json
由 stock-ml 的 scripts/sim_snapshot.py 生成（含全部模拟账户：净值/持仓/交易/曲线）。
"""
import json
import os
import subprocess

from flask import Blueprint

from ..envelope import ok, err

bp = Blueprint("sim", __name__, url_prefix="/api/sim")

STOCK_ML = os.environ.get("STOCK_ML_DIR", r"D:\小光工作区\projects\stock-ml\project\linglai")
STOCK_ML_PY = os.environ.get("STOCK_ML_PY", r"D:\小光工作区\projects\stock-ml\.venv\Scripts\python.exe")
SNAP = os.path.join(STOCK_ML, "output", "sim", "snapshot.json")


def _load():
    if not os.path.exists(SNAP):
        return None
    with open(SNAP, encoding="utf-8") as f:
        return json.load(f)


def _latest_trading_day():
    """取**最新交易日**（用 classroom 自己的 kline.db —— 它每天由 SC-UpdateNow 更新）。

    为什么不用 stock-ml 的 kline.db：那份会落后（2026-10-19 实测落后 1 个交易日），
    拿它当"今天"，就分不清"数据本来那样"和"确实停更了"。
    """
    import sqlite3
    # __file__ = <root>/backend/api/blueprints/sim.py
    # 要回到 <root> 需要 4 层：blueprints → api → backend → <root>
    _root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(
        os.path.abspath(__file__)))))
    dbf = os.path.join(_root, 'data', 'kline.db')
    if not os.path.isfile(dbf):
        return None
    try:
        con = sqlite3.connect(f'file:{dbf}?mode=ro', uri=True, timeout=15)
        row = con.execute("SELECT MAX(date) FROM kline_2026").fetchone()
        con.close()
        return row[0] if row else None
    except Exception:
        return None


def _trading_days_between(d0: str | None, d1: str | None) -> int | None:
    """d0（不含）到 d1（含）之间的**交易日数** —— 用 classroom kline.db 的真实日历。

    这样"10-16 → 10-19"会算成 **1** 个交易日（而非 3 个自然日），
    避免把周末算成停更。
    """
    if not d0 or not d1:
        return None
    import sqlite3
    # __file__ = <root>/backend/api/blueprints/sim.py
    # 要回到 <root> 需要 4 层：blueprints → api → backend → <root>
    _root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(
        os.path.abspath(__file__)))))
    dbf = os.path.join(_root, 'data', 'kline.db')
    if not os.path.isfile(dbf):
        return None
    try:
        con = sqlite3.connect(f'file:{dbf}?mode=ro', uri=True, timeout=15)
        n = con.execute(
            "SELECT COUNT(DISTINCT date) FROM kline_2026 WHERE date > ? AND date <= ?",
            (d0, d1)).fetchone()[0]
        con.close()
        return int(n)
    except Exception:
        return None


@bp.route("/accounts", methods=["GET"])
def accounts():
    d = _load()
    if d is None:
        return err(404, "no_snapshot", "模拟盘快照不存在——请先运行 stock-ml/scripts/sim_snapshot.py")
    # 附上新鲜度：让前端能按**交易日**判断是否停更（而不是按自然日，会把周末算进去）
    latest = _latest_trading_day()
    out = dict(d)
    out['freshness'] = {
        'latest_trading_day': latest,
        # 行情日期落后最新交易日多少个交易日（0/1 属正常——盘中当日数据尚未落库）
        'trading_days_behind': _trading_days_between(d.get('data_date'), latest),
        'snapshot_at': d.get('generated'),
    }
    return ok(out)


@bp.route("/refresh", methods=["POST"])
def refresh():
    """重新生成快照（调用 stock-ml 的 sim_snapshot.py）

    2026-10-26：先刷新实盘超额曲线（excess_track.py，失败不阻塞），再生成快照，
    保证页面上的超额数字和净值曲线是同一次刷新出来的。
    """
    script = os.path.join(STOCK_ML, "scripts", "sim_snapshot.py")
    if not os.path.exists(script):
        return err(404, "no_script", f"脚本不存在: {script}")
    excess_warn = None
    ex_script = os.path.join(STOCK_ML, "scripts", "excess_track.py")
    if os.path.exists(ex_script):
        try:
            r2 = subprocess.run([STOCK_ML_PY, ex_script], cwd=STOCK_ML,
                                capture_output=True, text=True, timeout=120,
                                encoding="utf-8", errors="replace")
            if r2.returncode != 0:
                excess_warn = (r2.stderr or r2.stdout or "")[-300:]
        except Exception as e:  # 超额曲线失败不能拖垮快照刷新
            excess_warn = str(e)
    try:
        r = subprocess.run([STOCK_ML_PY, script], cwd=STOCK_ML,
                           capture_output=True, text=True, timeout=180,
                           encoding="utf-8", errors="replace")
        if r.returncode != 0:
            return err(500, "refresh_failed", (r.stderr or r.stdout or "")[-500:])
        d = _load()
        msg = "快照已刷新" + (f"（超额曲线告警：{excess_warn}）" if excess_warn else "")
        return ok(d, message=msg)
    except Exception as e:
        return err(500, "refresh_error", str(e))


@bp.route("/health", methods=["GET"])
def health():
    d = _load()
    return ok({
        "snapshot_exists": d is not None,
        "generated": d.get("generated") if d else None,
        "data_date": d.get("data_date") if d else None,
        "accounts": len(d.get("accounts", [])) if d else 0,
        "stock_ml": STOCK_ML,
    })
