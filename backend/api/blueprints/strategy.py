# -*- coding: utf-8 -*-
"""策略蓝图 —— 展示实盘策略（pali）真正的决策结果。

董事长 2026-10-17 定调：*"开发软件要尽量为策略服务"*。
软件原先的「选股」是 `compute_factor_picks()` 全市场扫描，**与实盘无关**；
本蓝图负责把实盘策略的产出（决策 CSV + 排雷 JSON）如实暴露给界面。

## 只读
所有端点都**只读**策略侧文件，不做任何写操作，也不改策略参数。
参数仅有一个可选的 `date`（查询历史某日决策）。

## 口径
`pred` / `ff20` / `rank` / 排雷 `level` **一律原样透传**，软件侧不加工、不换算。
排雷缺失时标 `UNKNOWN` —— **未知 ≠ PASS**（本项目铁律之九），且 `buyable=false`。
"""
from flask import Blueprint, request

from ..envelope import ok, err
from .. import strategy_source as ss

bp = Blueprint("strategy", __name__, url_prefix="/api/strategy")


@bp.route("/picks")
def picks():
    """实盘策略的最新决策（含每条候选的排雷结论与"可否买入"）。

    查询参数：
      date=YYYYMMDD   可选；不传取最新
    """
    date8 = (request.args.get("date") or "").strip() or None
    if date8 is not None and not (date8.isdigit() and len(date8) == 8):
        return err(400, "bad_date", "date 需为 8 位 yyyymmdd")
    return ok(ss.strategy_picks(date8))


@bp.route("/dates")
def dates():
    """可用的决策日期列表（供界面做历史回看）。"""
    return ok({"dates": ss.list_decisions(60)})


@bp.route("/factor-ic")
def factor_ic():
    """**因子 IC 曲线** —— rank 与「未来 h 个交易日收益」的横截面相关性。

    因子值取 `-rank`，所以 **IC > 0 = 排名越靠前未来收益越高（正向有效）**，
    IC < 0 = 短期反转。这样曲线"在 0 上方 = 好"，比用原始 rank 直观。

    查询参数：`max_h` 最大持有期（默认 10，1~60）。

    严苛口径：只有「决策日 + h 个交易日的真实价格」都存在才算样本；
    每个持有期可用日期数 < 2 视为**不可用**（不硬给结论）。
    """
    from ..envelope import int_arg
    max_h = int_arg(request.args.get('max_h'), 10, 1, 60)
    return ok(ss.factor_ic(max_h))


@bp.route("/signal-detail")
def signal_detail():
    """**个股信号演变 + 同期收益对照**。

    董事长 2026-10-19：「把连续几日名次变化加上，看看持仓这一支这几天信号变化怎么样，
    同期收益最高的那只或几只形态是什么样的」。

    查询参数：
      `code`  目标股票（默认取当前持仓）
      `top`   同期收益最高的几只（默认 3，1~10）

    口径：观测点=有决策文件的交易日；价格取当日收盘；取不到价格的标的剔除不插值。
    """
    from ..envelope import int_arg
    code = (request.args.get('code') or '').strip() or None
    if code and not (code.isdigit() and len(code) == 6):
        return err(400, "bad_code", "code 需为 6 位数字")
    top_n = int_arg(request.args.get('top'), 3, 1, 10)
    return ok(ss.signal_detail(code, top_n))


@bp.route("/action")
def action():
    """**今日行动卡** —— 决策 + 排雷 + 硬约束合成一份可执行结论。

    回答盘前最关心的三件事：今天**买什么 / 卖什么 / 为什么**。
    · 买入候选按策略口径推导（`ff_ok=True` 中 rank 最靠前）
    · 每个阻塞项都写清原因（排雷否决 / 非主板 / 资金不足）
    · 输入缺失时 `ready=false` 并说明缺什么，**不猜结论**
    · 只给"能不能做"，**不执行任何交易动作**
    """
    return ok(ss.action_plan())


@bp.route("/trend")
def trend():
    """跨多日决策追踪：每只股票的 rank / pred / FF 变化 + rank 衍生指标。

    策略的续持/卖出判断依赖**跨日变化**（跌出 Top20% 或 FF 转好），
    单日快照看不出趋势 —— 这个端点补上那一层。

    `rank_mean / rank_std / rank_slope / days_in_top20 / top20_crossings`
    是为「rank 作为因子」准备的时序统计量。

    查询参数：`days`（默认 5，1~30）
    """
    from ..envelope import int_arg
    days = int_arg(request.args.get('days'), 5, 1, 30)
    return ok(ss.decision_trend(days))


@bp.route("/trend/export")
def trend_export():
    """导出决策追踪为 CSV —— 供**因子研究 / 模型训练**直接使用。

    宽表：`code,name,industry,rank_YYYYMMDD…,rank_mean,rank_std,rank_slope,
    days_in_top20,top20_crossings,rank_latest,pred_latest,ff_ok_latest,in_top20_latest`

    缺该日决策的格子**留空，不补值**（补值会污染训练标签）。
    全部为**池内排名**，非全市场排名。
    """
    from flask import Response
    from ..envelope import int_arg
    days = int_arg(request.args.get('days'), 5, 1, 30)
    csv_text = ss.trend_csv(days)
    if not csv_text:
        return err(404, "no_data", "没有可导出的决策数据")
    from datetime import datetime
    fname = f"strategy_trend_{datetime.now():%Y%m%d_%H%M}.csv"
    return Response(
        csv_text,
        # 只传 mimetype，让 Flask 自己补 charset —— 若这里写 'text/csv; charset=utf-8'
        # 会与 Flask 追加的 charset 拼成 "…; charset=utf-8; charset=utf-8"（实测踩过）
        mimetype='text/csv',
        headers={'Content-Disposition': f'attachment; filename="{fname}"'},
    )


@bp.route("/risk")
def risk():
    """最新一份排雷结果（全量，按 code 索引）。"""
    return ok(ss.latest_risk_check())


@bp.route("/meta")
def meta():
    """策略数据源的健康信息：路径、可用性、**池边界** —— 便于排查"为什么候选少了"。

    注意：`pool.size` 是**当前策略池**的大小（扩池后会变），
    调用方不要假设它是 100。
    """
    import os
    out = ss.output_dir()
    pinfo = ss.pool_info()
    return ok({
        'stockml_dir': ss.SM_DIR,
        'output_dir': out,
        'exists': os.path.isdir(out),
        'pool': pinfo,
        'pool_size': pinfo.get('size'),
        'risk_top_n': ss.RISK_TOP_N,
        'decisions': ss.list_decisions(5),
        'has_risk_check': ss.latest_risk_check().get('available'),
    })


@bp.route("/pool/reload", methods=["POST"])
def reload_pool():
    """池元数据缓存重载 —— **扩池后**若策略侧换了 pool_meta.json，调这个不用重启后端。"""
    ss.recount_pool()
    return ok(ss.pool_info(), message="池元数据已重载")
