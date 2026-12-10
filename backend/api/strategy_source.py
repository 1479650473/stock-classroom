# -*- coding: utf-8 -*-
"""实盘策略（pali）决策源 —— 把 stock-ml 的策略产出暴露给软件。

## 为什么要这一层
软件里原本的「选股」是 `compute_factor_picks()` **全市场扫描**，那套东西与**实盘无关**。
董事长 2026-10-17 定调：*"现在开发软件要尽量为策略服务"* ——
所以软件的选股模块应当**展示实盘策略（pali）真正的决策结果**，而不是另跑一套。

## 数据来源（全部只读，不改策略侧任何文件）
| 文件 | 内容 |
| --- | --- |
| `output/sim/decision_<date>.csv` | 每日决策：`code, pred, ff20, ff_ok, rank` |
| `output/risk_check_<date>_<hhmm>.json` | 排雷结果：`level` = PASS / CAUTION / REJECT，附 `flags` / `reds` / `yels` |
| `data/test_pool100/pool_meta.json` | 100 池的 `code -> name / industry` |
| `output/sim/AUTO_LOG.md` | 人工可读的执行日志（原样透传摘要） |

## 纪律
1. **只读**：绝不写策略侧目录。
2. **不猜**：文件缺失/为空时如实返回 `available: false` 与原因，**不编造候选**。
3. **口径一致**：`pred` 一律取自 decision CSV 原值，软件侧**不做任何加工/换算**。
4. **如实标注风险**：排雷的 `REJECT` 必须在展示层可见 ——
   否则用户会看到一个"策略看好但实际不能买"的标的（如 688521 科创板无权限）。
"""
from __future__ import annotations

import csv
import glob
import json
import os
import re

# ── 路径解析（照 trade_bridge 的自检风格，不靠心算层数）────────────────
_HERE = os.path.dirname(os.path.abspath(__file__))          # backend/api
ROOT = os.path.dirname(os.path.dirname(_HERE))               # stock-classroom
if not os.path.isdir(os.path.join(ROOT, 'backend')):
    _alt = os.path.dirname(ROOT)
    if os.path.isdir(os.path.join(_alt, 'backend')):
        ROOT = _alt

# 与 classroom 同级：<projects>/stock-ml
DEFAULT_SM_DIR = os.path.join(os.path.dirname(ROOT), 'stock-ml')
SM_DIR = os.environ.get('SC_STOCKML_DIR') or DEFAULT_SM_DIR


def linglai_dir() -> str:
    return os.path.join(SM_DIR, 'project', 'linglai')


def output_dir() -> str:
    return os.path.join(linglai_dir(), 'output')


def pool_from_decision_script() -> str | None:
    """读策略脚本里**声明的**池路径 —— 这是权威来源，优先级仅次于环境变量。

    ## 为什么必须这么做（踩坑记录）
    `data/` 下有 9 个 `test_pool100*` 变体（v2/v3/v4/fix/fix2…），
    **它们包含的 100 只代码完全相同**，只有特征/数据版本不同。
    所以"按代码匹配"会全部并列 100/100，退化成谁新选谁 ——
    实测就挑错了 `test_pool100_v4fix2`，而策略用的是 `test_pool100`。

    → 正确做法：**读 `daily_decision.py` 里 `POOL = os.path.join(ROOT, 'data', ...)` 的声明**。
      这是策略自己在说"我用哪个池"，比任何启发式都可靠。
      解析失败就返回 None（调用方退回代码匹配），**不猜**。

    只读脚本文本，不 import、不执行 —— 不触碰策略侧任何东西。
    """
    script = os.path.join(linglai_dir(), 'scripts', 'daily_decision.py')
    if not os.path.isfile(script):
        return None
    try:
        with open(script, 'r', encoding='utf-8') as f:
            src = f.read()
    except Exception:
        return None

    # 形如：POOL = os.path.join(ROOT, 'data', 'test_pool100', 'pool_meta.json')
    m = re.search(
        r"POOL\s*=\s*os\.path\.join\(\s*ROOT\s*,\s*['\"]data['\"]\s*,\s*['\"]([^'\"]+)['\"]\s*,\s*['\"]pool_meta\.json['\"]\s*\)",
        src,
    )
    if not m:
        return None
    p = os.path.join(SM_DIR, 'data', m.group(1), 'pool_meta.json')
    return p if os.path.isfile(p) else None


def list_pool_candidates() -> list[dict]:
    """列出所有候选池及各自规模（仅供诊断/UI 显示，不用于猜测）。"""
    data_dir = os.path.join(SM_DIR, 'data')
    out = []
    if not os.path.isdir(data_dir):
        return out
    cands = glob.glob(os.path.join(data_dir, 'test_pool*', 'pool_meta.json'))
    if not cands:
        cands = glob.glob(os.path.join(data_dir, '*', 'pool_meta.json'))
    for p in sorted(set(cands)):
        j = _read_json(p)
        codes = set()
        if isinstance(j, dict) and isinstance(j.get('pool'), list):
            codes = {str(it.get('code') or '').strip() for it in j['pool']}
            codes.discard('')
        out.append({
            'path': p,
            'name': os.path.basename(os.path.dirname(p)),
            'size': len(codes),
            'mtime': os.path.getmtime(p) if os.path.isfile(p) else 0,
        })
    return out


def pool_path(codes: set[str] | None = None) -> str | None:
    """定位策略池的 pool_meta.json —— **池无关**，且**以策略实际使用的为准**。

    董事长 2026-10-17：「我下一步会做**扩池**」，所以不能写死 `test_pool100`、不能假设规模 100。

    ## ⚠️ 这里踩过一个坑（必须记下来）
    第一版做法是"取池最大、并列取最新" —— 结果挑中了 `test_pool100_v4fix2`，
    而策略实际用的是 `test_pool100`（`daily_decision.py` 里写死的）。
    **"猜一个更新/更大的池"会静默用错池**，名称/行业全部对不上，且很难发现。

    ## 现在的做法：**用决策结果反查匹配（自校验）**
    传入 `codes`（来自 decision CSV 的实际打分代码），选**代码交集最大**的池。
    这样"策略用哪个池"由策略自己的产出来证明，而不是靠猜：
      · 扩池后新池自然包含新代码 → 自动匹配到新池，软件零改动
      · 匹配度过低说明池文件与决策不一致 → 由 `pool_info.matched` 暴露给界面

    查找顺序（**权威优先，猜测垫底**）：
      1. 环境变量 `SC_STRATEGY_POOL` —— 显式指定，最高优先级
      2. **策略脚本 `daily_decision.py` 里声明的 POOL** —— 权威来源（见下方踩坑记录）
      3. 按 `codes` 交集最大挑选（并列时偏好更大池）
      4. 无 `codes` 时：池最大 → 最新（仅兜底，调用方应视为"推断"）

    ## ⚠️ 这里踩过一个坑（必须记下来）
    第一版做法是"取池最大、并列取最新" —— 挑中了 `test_pool100_v4fix2`，
    而策略实际用的是 `test_pool100`（`daily_decision.py` 里写死的）。
    **9 个 `test_pool100*` 变体的 100 只代码完全相同**，所以"按代码匹配"也全并列，
    仍会退化成谁新选谁 → **仍然选错**。
    最终解法：**读策略脚本里的声明**（`pool_from_decision_script()`），那是策略自己说的。
    """
    explicit = os.environ.get('SC_STRATEGY_POOL')
    if explicit and os.path.isfile(explicit):
        return explicit

    # 权威：策略脚本声明的池
    declared = pool_from_decision_script()
    if declared:
        return declared

    cands = [c for c in list_pool_candidates() if os.path.isfile(c['path'])]
    if not cands:
        return None

    if codes:
        def _overlap(c: dict) -> tuple[int, int, float]:
            j = _read_json(c['path'])
            pset = set()
            if isinstance(j, dict) and isinstance(j.get('pool'), list):
                pset = {str(it.get('code') or '').strip() for it in j['pool']}
            return (len(pset & codes), c['size'], c['mtime'])
        return max(cands, key=_overlap)['path']

    return max(cands, key=lambda c: (c['size'], c['mtime']))['path']


def _read_json(path: str):
    try:
        with open(path, 'r', encoding='utf-8-sig') as f:
            return json.load(f)
    except Exception:
        return None


# ── 策略池：code -> {name, industry} ───────────────────────────────────
# 缓存按「池文件路径」建键 —— 池的选择依赖决策代码（自校验），
# 不同日期/不同池之间不能共用一份缓存。
_pool_cache: dict[str, dict] = {}


def load_pool(codes: set[str] | None = None) -> dict:
    """读策略池元数据（code -> {name, industry}）。**池无关**：路径由 pool_path(codes) 决定。

    失败返回空 dict（调用方按"无名称"降级展示，绝不编造名称）。
    """
    p = pool_path(codes)
    if not p:
        return {}
    if p in _pool_cache:
        return _pool_cache[p]
    j = _read_json(p)
    out: dict = {}
    if isinstance(j, dict) and isinstance(j.get('pool'), list):
        for it in j['pool']:
            c = str(it.get('code') or '').strip()
            if c:
                out[c] = {'name': it.get('name') or '', 'industry': it.get('industry') or ''}
    _pool_cache[p] = out
    return out


def pool_info(codes: set[str] | None = None) -> dict:
    """池的元信息，供界面显示"池有多大、叫什么、匹配度如何"。

    扩池后 `size` 会自动变化 —— 前端**不要写死 100**。
    `matched` = 池与决策代码的交集数，用于暴露"池文件与决策不一致"。
    """
    pool = load_pool(codes)
    p = pool_path(codes)
    j = _read_json(p) if p else None
    meta = {}
    if isinstance(j, dict):
        for k in ('total_samples', 'n_sectors', 'test_start'):
            if k in j:
                meta[k] = j[k]
    pset = set(pool.keys())
    return {
        'path': p,
        'name': os.path.basename(os.path.dirname(p)) if p else None,
        'size': len(pset),
        'meta': meta,
        # 自校验：决策里有多少只能在这个池里找到（< size 说明可能选错了池）
        'matched': (len(pset & codes) if codes else None),
        'candidates': list_pool_candidates(),
    }


def recount_pool() -> None:
    """清池缓存（扩池后若策略侧换了 pool_meta.json，重载时用）。"""
    _pool_cache.clear()


# ── 决策 CSV ───────────────────────────────────────────────────────────

def list_decisions(limit: int = 30) -> list[str]:
    """列出可用的决策日期（降序）。文件名形如 decision_20261015.csv。"""
    pat = os.path.join(output_dir(), 'sim', 'decision_*.csv')
    out = []
    for p in glob.glob(pat):
        m = re.search(r'decision_(\d{8})\.csv$', os.path.basename(p))
        if m:
            out.append(m.group(1))
    return sorted(out, reverse=True)[:limit]


def load_decision(date8: str | None = None) -> dict:
    """读某日决策。date8 为空则取最新。

    返回：
      { available, date, source, items: [{code,name,industry,pred,ff20,ff_ok,rank}], reason }
    """
    dates = list_decisions(1)
    d = date8 or (dates[0] if dates else None)
    if not d:
        return {'available': False, 'date': None, 'items': [],
                'reason': f'未找到任何 decision_*.csv（期望目录 {os.path.join(output_dir(), "sim")}）'}

    path = os.path.join(output_dir(), 'sim', f'decision_{d}.csv')
    if not os.path.isfile(path):
        return {'available': False, 'date': d, 'items': [], 'reason': f'文件不存在: {path}'}

    # 两遍：先解析 CSV 拿到真实代码集合，再用它**自校验**出正确的池
    # （池路径依赖决策代码，不能先猜池、再解析决策 —— 那样会静默用错池）
    raw = []
    try:
        with open(path, 'r', encoding='utf-8-sig', newline='') as f:
            for row in csv.DictReader(f):
                code = str(row.get('code') or '').strip()
                if not code:
                    continue

                def _f(k):
                    v = row.get(k)
                    try:
                        return float(v) if v not in (None, '') else None
                    except (TypeError, ValueError):
                        return None

                ff_ok_raw = str(row.get('ff_ok') or '').strip().lower()
                raw.append({
                    'code': code,
                    'pred': _f('pred'),
                    'ff20': _f('ff20'),
                    'ff_ok': ff_ok_raw in ('true', '1', 'yes'),
                    'rank': _f('rank'),
                })
    except Exception as e:
        return {'available': False, 'date': d, 'items': [], 'reason': f'解析失败: {type(e).__name__}: {e}'}

    codes = {r['code'] for r in raw}
    pool = load_pool(codes)
    items = [{
        **r,
        'name': (pool.get(r['code']) or {}).get('name') or '',
        'industry': (pool.get(r['code']) or {}).get('industry') or '',
    } for r in raw]

    items.sort(key=lambda x: (x['rank'] is None, x['rank'] or 0))
    return {
        'available': True, 'date': d, 'items': items,
        'source': os.path.relpath(path, SM_DIR).replace('\\', '/'),
        'total': len(items),
        'codes': codes,
    }


# ── 排雷（risk_check） ─────────────────────────────────────────────────

def latest_risk_check() -> dict:
    """取最新一份排雷结果。

    返回 { available, ts, file, by_code: {code: {level, flags, reds, yels, ann_total, fin}}, reason }
    """
    files = glob.glob(os.path.join(output_dir(), 'risk_check_*.json'))
    if not files:
        return {'available': False, 'by_code': {},
                'reason': f'未找到 risk_check_*.json（期望目录 {output_dir()}）'}
    path = max(files, key=os.path.getmtime)
    j = _read_json(path)
    if not isinstance(j, list):
        return {'available': False, 'by_code': {}, 'reason': f'内容不是数组: {os.path.basename(path)}'}

    by_code = {}
    for it in j:
        c = str(it.get('code') or '').strip()
        if c:
            by_code[c] = {
                'level': it.get('level') or 'UNKNOWN',
                'flags': it.get('flags') or [],
                'reds': it.get('reds') or [],
                'yels': it.get('yels') or [],
                'ann_total': it.get('ann_total'),
                'fin': it.get('fin'),
                'name': it.get('name') or '',
            }
    m = re.search(r'risk_check_(\d{8})_(\d{4})\.json$', os.path.basename(path))
    ts = f'{m.group(1)} {m.group(2)[:2]}:{m.group(2)[2:]}' if m else None
    return {'available': True, 'ts': ts, 'file': os.path.basename(path), 'by_code': by_code}


# 排雷深度：pali 用 `risk_check.py --from-decision --top N`，默认 N=15。
# ⚠️ 不要用"已检查记录里的最大 rank"反推深度：若一次运行只成功返回 1 条，
#    会把深度算成 1，导致其余 14 条本该"未知"的显示成"未排雷"。
#    这里用**显式配置**（与 pali 的 --top 默认值一致），并允许环境变量覆盖。
try:
    RISK_TOP_N = int(os.environ.get('SC_RISK_TOP_N') or 15)
except ValueError:
    RISK_TOP_N = 15


# ── 战略硬约束（写在这里，避免散落）──────────────────────────────────
# 来自 AUTO_LOG 头部：「单笔≤4000元 | 每日≤1买1卖 | 只主板 | 只买PASS | 不融资融券」
def is_main_board(code: str) -> bool:
    """是否主板。主板 = 沪 600/601/603/605、深 000/001/002/003。

    科创板(688/689)、创业板(300/301)、北交所(8xx/4xx) 都**不是**主板 ——
    实测 688521 芯原股份 曾因"账户无权限"实际不可买，故必须在界面上标出来。
    """
    c = str(code or '').strip()
    if len(c) != 6 or not c.isdigit():
        return False
    return c[:3] in ('600', '601', '603', '605', '000', '001', '002', '003')


class Board:
    MAIN = 'main'
    STAR = 'star'      # 科创板
    GEM = 'gem'        # 创业板
    BSE = 'bse'        # 北交所
    OTHER = 'other'


def board_of(code: str) -> str:
    c = str(code or '').strip()
    if len(c) != 6 or not c.isdigit():
        return Board.OTHER
    p = c[:3]
    if p in ('600', '601', '603', '605', '000', '001', '002', '003'):
        return Board.MAIN
    if p in ('688', '689'):
        return Board.STAR
    if p in ('300', '301'):
        return Board.GEM
    if c[0] in ('4', '8'):
        return Board.BSE
    return Board.OTHER


BOARD_CN = {Board.MAIN: '主板', Board.STAR: '科创板', Board.GEM: '创业板',
            Board.BSE: '北交所', Board.OTHER: '其它'}


# ── 策略执行摘要（AUTO_LOG.md，人工可读，只把结论段摘出来）─────────────

def strategy_summary(max_lines: int = 40) -> dict:
    """从 AUTO_LOG.md 摘出"最近一个交易日"的要点段（只读、不改写）。

    目的：让界面能回答"策略今天到底做了什么决定"，而不只是列一堆候选。
    找不到就如实返回 available=False，不编造。
    """
    path = os.path.join(output_dir(), 'sim', 'AUTO_LOG.md')
    if not os.path.isfile(path):
        return {'available': False, 'reason': f'未找到 AUTO_LOG.md（{path}）'}
    try:
        with open(path, 'r', encoding='utf-8') as f:
            lines = f.read().splitlines()
    except Exception as e:
        return {'available': False, 'reason': f'读取失败: {type(e).__name__}'}

    # 找最近的 "## YYYY-MM-DD" 段
    heads = [i for i, l in enumerate(lines) if re.match(r'^##\s+\d{4}-\d{2}-\d{2}', l)]
    if not heads:
        return {'available': False, 'reason': '未找到日期章节'}
    start = heads[-1]
    title = lines[start].lstrip('# ').strip()
    body = [l for l in lines[start + 1:] if not re.match(r'^##\s', l)]
    picked = [l for l in body if l.strip().startswith('-')][:max_lines]
    return {'available': True, 'date': title, 'lines': picked}


POSITION_FILE = 'pali_position.json'


def load_position() -> dict | None:
    """读 pali 当前持仓。

    ## 为什么从 AUTO_LOG 解析而不是读某个 JSON
    策略侧**没有**持仓 JSON —— 持仓的事实记录在 `output/sim/AUTO_LOG.md` 的
    「持仓/资金」行里（人工可读）。`live.db` 只有 `kline_sim/update_log/signals`，无持仓表。
    所以这里解析 AUTO_LOG 中**最后一次出现**的持仓行，并如实标注来源。

    优先仍读可选约定文件 `pali_position.json`（策略侧若将来写了就用它，更结构化）。

    返回 { code, qty, source, raw } 或 None（**读不到就返回 None，绝不猜**）。
    """
    j = _read_json(os.path.join(output_dir(), POSITION_FILE))
    if isinstance(j, dict) and j.get('code'):
        return {**j, 'source': POSITION_FILE}

    path = os.path.join(output_dir(), 'sim', 'AUTO_LOG.md')
    if not os.path.isfile(path):
        return None
    try:
        with open(path, 'r', encoding='utf-8') as f:
            lines = f.read().splitlines()
    except Exception:
        return None

    # 从后往前找第一条能解析出「持仓 <代码> <名称> <数量> 股」的行
    # 实测样例：- 持仓/资金：… 持仓 002659×700、可用 262.54（沿用晨间核对值）
    #           - 持仓：002659 凯文教育 700 股 | 成本 4.6775 | 收盘 4.79 …
    pat_a = re.compile(r'持仓\s*(\d{6})\s*[×x*]\s*([\d,]+)')
    pat_b = re.compile(r'持仓[：:]\s*(\d{6})\s+(\S+)\s+([\d,]+)\s*股')
    for line in reversed(lines):
        m = pat_b.search(line)
        if m:
            return {'code': m.group(1), 'name': m.group(2),
                    'qty': int(m.group(3).replace(',', '')),
                    'source': 'AUTO_LOG.md', 'raw': line.strip()}
        m = pat_a.search(line)
        if m:
            return {'code': m.group(1), 'qty': int(m.group(2).replace(',', '')),
                    'source': 'AUTO_LOG.md', 'raw': line.strip()}
        if '空仓' in line and '持仓' in line:
            return {'code': None, 'qty': 0, 'source': 'AUTO_LOG.md', 'raw': line.strip()}
    return None


# ── 账户读数（AUTO_LOG，人工核对过的干净文本）────────────────────────────

def log_section_dates() -> list[str]:
    """AUTO_LOG.md 里所有日期的章节（**文件顺序，新→旧**）。"""
    path = os.path.join(output_dir(), 'sim', 'AUTO_LOG.md')
    if not os.path.isfile(path):
        return []
    try:
        with open(path, 'r', encoding='utf-8') as f:
            src = f.read()
    except Exception:
        return []
    return re.findall(r'^##\s+(\d{4}-\d{2}-\d{2})', src, flags=re.M)


def account_estimate(upto: str | None = None) -> dict:
    """从 AUTO_LOG.md 解析**账户读数**（持仓/可用资金/总资产/市值/浮盈/当日盈亏）。

    ## 为什么这里可以解析，而快照的 OCR 文本不行
    AUTO_LOG 是**人工核对后写的**结构化文本，字段带明确标签、数字干净：
      · `资金：可用 262.54（vs 昨日 262.34）| 持仓 002659×700 @4.6772 现价 4.80 市值 3367 浮盈 +92.97`
      · `持仓：700 股 @成本 4.6775 | 可用 262.34 | 市值 3248`
      · `当日盈亏：… | 市值 3339 | 持仓浮盈 +64.75 | 总资产 ≈3601.5`

    而快照里的 `positions_text` 是**屏幕 OCR 原文**（`証 券 代 码 L` 逐字空格、`訕里` 错字、
    全角句点连写），解析必然出错 —— 在交易软件里**输出错数字比不输出更危险**，故弃用 OCR 解析。

    ## 做法
    文件是**新→旧**排列（`## 2026-10-16` 在最前），所以**按章节解析、优先取最新**。
    ⚠️ 踩过的坑：第一版用 `reversed(lines)` 从后往前扫，结果从**最旧**的章节开始，
    解出了 10-13 的数据却当成最新 —— **方向错了，数字就错**。
    现在：把文件切成 {日期: [行]}，按文件顺序（新→旧）逐章节解析，
    取**第一个字段足够完整**的章节。
    解析不到的字段**留 None，绝不臆造**。

    ## 参数
    `upto`：只考虑该日期及更早的章节（YYYY-MM-DD）。
    用于 `account_history()` 逐日回放 —— **同一段解析逻辑，不重复实现**。
    """
    path = os.path.join(output_dir(), 'sim', 'AUTO_LOG.md')
    if not os.path.isfile(path):
        return {'available': False, 'reason': f'未找到 AUTO_LOG.md（{path}）'}
    try:
        with open(path, 'r', encoding='utf-8') as f:
            lines = f.read().splitlines()
    except Exception as e:
        return {'available': False, 'reason': f'读取失败: {type(e).__name__}'}

    # 切章节：保持文件顺序（新 → 旧）
    sections: list[tuple[str | None, list[str]]] = []
    cur_date: str | None = None
    cur_lines: list[str] = []
    for ln in lines:
        m = re.match(r'^##\s+(\d{4}-\d{2}-\d{2})', ln)
        if m:
            if cur_lines or cur_date:
                sections.append((cur_date, cur_lines))
            cur_date, cur_lines = m.group(1), []
            continue
        if re.match(r'^##\s', ln):      # 非日期章节（如「日志规范」）→ 结束当前
            sections.append((cur_date, cur_lines))
            cur_date, cur_lines = None, []
            continue
        cur_lines.append(ln)
    if cur_lines or cur_date:
        sections.append((cur_date, cur_lines))

    P = {
        # 注意：这里的键名用 `cash` 表示「可用资金」，**不能叫 available** ——
        # 外层还有个布尔 `available`（本条读数是否解析成功），两者同名会互相覆盖
        # （踩过：布尔 True 把 262.54 覆盖成了 1，自洽校验直接炸）。
        'cash': re.compile(r'可用[资金]*\s*([\d,]+\.?\d*)'),
        'total_assets': re.compile(r'总资产\s*[≈~]?\s*([\d,]+\.?\d*)'),
        'market_value': re.compile(r'市值\s*([\d,]+\.?\d*)'),
        'float_pnl': re.compile(r'浮盈\s*([-−+]?[\d,]+\.?\d*)'),
        'price': re.compile(r'现价\s*([\d.]+)'),
        'code_qty': re.compile(r'(\d{6})\s*[×xX*]\s*([\d,]+)'),
        'qty_only': re.compile(r'持仓[：:]\s*([\d,]+)\s*股'),
        'assets_only': re.compile(r'(?<!总)资产\s*([\d,]+\.?\d*)'),
        # 「（当日 +7）」这种写法。注意 `当日盈亏：002659` 里「当日」后接「盈亏」不是数字，不会误匹配
        'day_pnl': re.compile(r'当日\s*([+-]?[\d,]+\.?\d*)\s*[)）]'),
        # 「账户 3510.54」（周报基线写法）
        'account_total': re.compile(r'账户\s*([\d,]+\.?\d*)'),
        'cost_hold': re.compile(r'@\s*(?:成本\s*)?([\d.]+)'),
        'stale': re.compile(r'沿用.*核对值'),
    }

    def _num(s: str) -> float | None:
        try:
            # 归一：去掉 markdown 粗体星号与千分位；全角/Unicode 负号 → ASCII '-'
            t = str(s).replace('*', '').replace(',', '').replace('−', '-').replace('－', '-')
            return float(t)
        except (TypeError, ValueError):
            return None

    def _clean(line: str) -> str:
        """把 AUTO_LOG 的行归一成便于正则的形态。

        AUTO_LOG 里到处是 markdown 格式：`总资产 ≈**3510.5**`、`持仓浮盈 **−26.25**`。
        星号会把数字和标签隔开，导致 `总资产\\s*[≈~]?\\s*(\\d+)` 匹配不到
        （踩过：收盘那行整条解析失败，`close` 返回 null）。
        所以先去掉 `*`、把 Unicode 负号换成 ASCII `-`。
        """
        return line.replace('*', '').replace('−', '-').replace('－', '-')

    def parse_section(date: str | None, body: list[str]) -> dict:
        """解析一个交易日的账户状态，**以"最新一处提到"为准**。

        ## ⚠️ 这里推翻了前两版的设计（两次都是因为"选取依据"错了）

        **第一版**：逐字段填充（缺哪个补哪个）→ 把同一天不同时点的数字混在一起
        （`市值 3248` 收盘配 `总资产 3566.54` 盘前，差 262.54），数字不自洽。
        当时的结论是"不能跨行拼"，改成了——

        **第二版**：**一行 = 一条完整读数**，挑"字段最多"的那行。
        结果挑中了 09:35 的盘中核对行（6 个字段），
        于是界面显示 `浮盈 +29.97 / 市值 3304` ——
        **但当天收盘实际是 `浮盈 −26.25 / 市值 3248`**（董事长一眼看出不对）。
        教训：**账户总览要的是"最新状态"，不是"字段最全的那条"**。

        **这一版**：**每个字段取当天最后一次出现的值**（从后往前扫，先到先得）。
        各字段各自来自"它最近一次被记录的那一行"，并且**记录 provenance**。
        跨行是必要的（收盘行常缺「可用」，周报行常缺「市值」），
        但只要每项都取"最新一次记录"，拼出来就是**当前真实状态**，
        而且能用恒等式验证（实测拼出来仍完全自洽）。
        """
        cands = []
        for idx, raw_ln in enumerate(x.strip() for x in body):
            if not raw_ln.startswith('-'):
                continue
            s = _clean(raw_ln)      # 去 markdown 星号 / Unicode 负号
            c = {'idx': idx, 'code': None, 'qty': None, 'cost': None, 'price': None,
                 'market_value': None, 'float_pnl': None, 'day_pnl': None,
                 'cash': None, 'total_assets': None, 'raw': raw_ln[:200],
                 'carried_over': bool(P['stale'].search(s))}

            m = P['code_qty'].search(s)
            if m:
                c['code'], c['qty'] = m.group(1), _num(m.group(2))
            if c['qty'] is None:
                m = P['qty_only'].search(s)
                if m:
                    c['qty'] = _num(m.group(1))
            # 成本只从「持仓」行取，别拿成交行的「买入 700@4.67」当成本
            if '持仓' in s:
                m = P['cost_hold'].search(s)
                if m:
                    c['cost'] = _num(m.group(1))
            for key in ('cash', 'total_assets', 'market_value', 'float_pnl',
                        'price', 'day_pnl'):
                m = P[key].search(s)
                if m:
                    c[key] = _num(m.group(1))
            if c['total_assets'] is None:
                m = P['assets_only'].search(s)
                if m:
                    c['total_assets'] = _num(m.group(1))
            # 「账户 3510.54」这种周报基线写法
            if c['total_assets'] is None:
                m = P['account_total'].search(s)
                if m:
                    c['total_assets'] = _num(m.group(1))

            c['n_fields'] = sum(1 for k in ('code', 'qty', 'cash', 'total_assets',
                                            'market_value', 'price')
                                if c[k] is not None)
            cands.append(c)

        if not cands:
            return {'as_of': date, 'available': False, 'raw': []}

        # ── 主读数：每个字段取「当天最后一次出现」 ──
        latest: dict = {}
        src: dict = {}
        FIELDS = ('code', 'qty', 'cost', 'cash', 'total_assets',
                  'market_value', 'float_pnl', 'day_pnl')
        for c in reversed(cands):           # 从最晚的行开始
            for k in FIELDS:
                if latest.get(k) is None and c.get(k) is not None:
                    latest[k] = c[k]
                    src[k] = c['idx']

        # 现价必须与「市值」来自**同一行** —— 否则会出现"盘中价 4.72 配收盘市值 3248"
        # 这种自相矛盾的组合（踩过：界面显示现价 4.72 但 3248/700 = 4.64）。
        # 取市值来源那一行；该行没有现价就用 市值/数量 推导（整股场景下精确）。
        mv_src_idx = src.get('market_value')
        price_src = next((c for c in cands if c['idx'] == mv_src_idx), None) if mv_src_idx is not None else None
        if price_src is not None and price_src['price'] is not None:
            latest['price'] = price_src['price']
            src['price'] = price_src['idx']
        elif latest.get('market_value') is not None and latest.get('qty'):
            latest['price'] = round(latest['market_value'] / latest['qty'], 4)
            src['price'] = mv_src_idx
        else:
            latest['price'] = None

        # 盘中参照：字段最多的那条（通常就是 09:35 的「核对」行），供界面做对照
        intraday = None
        strongest = max(cands, key=lambda c: (c['n_fields'], c['idx']))
        if strongest['n_fields'] >= 3 and strongest['idx'] != max(src.values() or [0]):
            intraday = {
                'market_value': strongest['market_value'],
                'float_pnl': strongest['float_pnl'],
                'total_assets': strongest['total_assets'],
                'price': strongest['price'],
                'cash': strongest['cash'],
                'raw': strongest['raw'],
            }

        out = {**latest, 'as_of': date, 'intraday': intraday,
               'candidates': len(cands), 'field_sources': src,
               'has_reading': sum(1 for k in ('cash', 'total_assets', 'market_value')
                                  if latest.get(k) is not None) >= 2}
        return out

    best = None
    for date, body in sections:
        if not date:
            continue
        # 只考虑 upto 及更早（历史回放用）
        if upto and date > upto:
            continue
        got = parse_section(date, body)
        # 文件是新→旧：**第一个有读数的章节就是最新的**，直接用它
        if got.get('has_reading'):
            best = got
            break
        if best is None and got.get('candidates'):
            best = got

    if not best or not best.get('has_reading'):
        return {'available': False, 'reason': 'AUTO_LOG.md 里未解析到账户读数'}

    if best.get('code'):
        pool = load_pool({best['code']})
        best['name'] = (pool.get(best['code']) or {}).get('name') or None

    # ── 算术自校验：把"能不能对上账"这件事显式算出来，别让用户自己去核 ──
    # 恒等式：持仓市值 + 可用资金 == 总资产
    # 若不等，说明这条读数本身有问题（多半是跨时点拼）→ 界面必须警示。
    mv, cash, ta = best.get('market_value'), best.get('cash'), best.get('total_assets')
    checks = {}
    if mv is not None and cash is not None and ta is not None:
        left = mv + cash
        diff = abs(left - ta)
        checks['assets_identity'] = {
            'ok': diff <= 1.0,          # 容忍 1 元内的四舍五入
            'left': round(left, 2),
            'right': round(ta, 2),
            'diff': round(diff, 2),
            'formula': '持仓市值 + 可用资金 = 总资产',
        }

    # 浮盈自校验：成本额 = 市值 - 浮盈，应约等于 数量 × 成本价
    qty, cost, pnl = best.get('qty'), best.get('cost'), best.get('float_pnl')
    if mv is not None and qty and cost and pnl is not None:
        cost_amount = mv - pnl
        implied = cost_amount / qty
        checks['pnl_identity'] = {
            'ok': abs(implied - cost) <= 0.01,
            'cost_amount': round(cost_amount, 2),
            'implied_cost': round(implied, 4),
            'stated_cost': round(cost, 4),
            'formula': '市值 − 浮盈 = 成本额 = 数量 × 成本价',
        }

    best['checks'] = checks
    best['available'] = True
    best['source'] = 'AUTO_LOG.md（策略侧人工核对记录）'
    return best


def account_history() -> dict:
    """账户历史：AUTO_LOG 每天一条「当日最终读数」，按日期**升序**返回。

    ## 只输出真实存在的记录，不插值、不补齐
    AUTO_LOG 目前只有 5 个交易日（2026-10-12 ~ 10-16）。**没有的日子就是没有**，
    不能拿前一天的值补上 —— 那是编造数据。
    所以返回里带 `days` 与 `range`，界面必须如实说明"共 N 天"。

    ## 复用
    逐日调用 `account_estimate(upto=date)`，**同一套解析逻辑**，避免两份实现漂移。
    每个日期拿到的是"截至当天为止的最新读数"，即当天最终状态。
    """
    dates = log_section_dates()
    if not dates:
        return {'available': False, 'reason': 'AUTO_LOG.md 里没有日期章节', 'items': []}

    items = []
    for d in sorted(dates):          # 升序：最旧 → 最新
        e = account_estimate(upto=d)
        if not e.get('available'):
            continue
        items.append({
            'date': e.get('as_of') or d,
            'total_assets': e.get('total_assets'),
            'market_value': e.get('market_value'),
            'cash': e.get('cash'),
            'float_pnl': e.get('float_pnl'),
            'day_pnl': e.get('day_pnl'),
            'price': e.get('price'),
            'qty': e.get('qty'),
            'code': e.get('code'),
            'checks_ok': all((v or {}).get('ok') for v in (e.get('checks') or {}).values())
                         if e.get('checks') else None,
        })

    return {
        'available': bool(items),
        'items': items,
        'days': len(items),
        'range': [items[0]['date'], items[-1]['date']] if items else None,
        'source': 'AUTO_LOG.md（策略侧每日核对记录，非逐笔实时）',
        # 说明：这是"有记录的天数"，不是连续交易日 —— 中间可能有缺失
        'note': '仅包含 AUTO_LOG 中有核对记录的日期，未做插值补齐',
    }


# ── 多日决策追踪 ───────────────────────────────────────────────────────

def decision_trend(days: int = 5) -> dict:
    """跨多日汇总每只股票的 rank / pred / FF 变化 —— 看"策略在看什么、在变什么"。

    ## 为什么需要这个
    选股页原来只能看**单日快照**。但策略的续持/卖出判断恰恰依赖**跨日变化**：
      · 卖出条件之一：**跌出 Top20%**（rank > 阈值）
      · 卖出条件之二：**FF 转好**
    只看一天，看不出"它正在逼近门槛"还是"刚掉出去"，也就看不出风险。

    ## 口径
    · 每天一份 `decision_<date>.csv`；**只汇总真实存在的日期**，缺的日子留空，
      不插值、不填补（与 account_history 同一纪律）
    · `rank` 原样透传；`delta` = 最新 rank − 最早 rank（负数 = 排名上升/更靠前）
    · Top20% 阈值按**当日实际打分只数**算（`max(1, round(n*0.2))`），逐日各自计算
    """
    dates = list_decisions(max(1, min(30, days)))
    if not dates:
        return {'available': False, 'reason': '未找到任何 decision_*.csv', 'dates': [], 'items': []}

    dates_asc = sorted(dates)          # 升序：旧 → 新
    pool = load_pool()
    # code -> {date: {rank,pred,ff_ok}}
    series: dict[str, dict[str, dict]] = {}
    thresholds: dict[str, int] = {}

    for d in dates_asc:
        dec = load_decision(d)
        if not dec.get('available'):
            continue
        items = dec.get('items') or []
        thresholds[d] = max(1, int(round(len(items) * 0.2)))
        for it in items:
            c = it['code']
            series.setdefault(c, {})[d] = {
                'rank': it.get('rank'),
                'pred': it.get('pred'),
                'ff_ok': it.get('ff_ok'),
            }

    if not series:
        return {'available': False, 'reason': '决策文件都解析失败', 'dates': dates_asc, 'items': []}

    rows = []
    for code, by_date in series.items():
        meta = pool.get(code) or {}
        # 最新一天有数据的那天
        latest_date = max(by_date.keys())
        # 最早一天有数据的那天
        first_date = min(by_date.keys())
        r_latest = by_date[latest_date].get('rank')
        r_first = by_date[first_date].get('rank')
        p_latest = by_date[latest_date].get('pred')
        p_first = by_date[first_date].get('pred')
        thr_latest = thresholds.get(latest_date)

        # ── rank 衍生指标（2026-10-18 新增）──
        # 董事长说会把 rank 作为因子加入训练，所以这里把 rank 的**时序统计特征**
        # 一并算出来：均值、波动、斜率（动量）、连续在 Top20 天数、进出次数。
        # 这些正是评估"rank 是否是好因子"最直观的量，且导出后可直接喂模型。
        pts = [(d, (by_date.get(d) or {}).get('rank')) for d in dates_asc]
        pts = [(i, r) for i, (d, r) in enumerate(pts) if r is not None]
        rank_vals = [r for _, r in pts]
        n = len(rank_vals)
        rank_mean = (sum(rank_vals) / n) if n else None
        rank_std = None
        if n >= 2:
            m = rank_mean
            rank_std = (sum((x - m) ** 2 for x in rank_vals) / (n - 1)) ** 0.5
        # 最小二乘斜率：<0 表示排名在改善（数值变小）
        rank_slope = None
        if n >= 2:
            xs = [float(i) for i, _ in pts]
            ys = [float(r) for _, r in pts]
            mx, my = sum(xs) / n, sum(ys) / n
            den = sum((x - mx) ** 2 for x in xs)
            if den:
                rank_slope = sum((xs[k] - mx) * (ys[k] - my) for k in range(n)) / den
        # 连续在 Top20 的天数（以最新一天往前数，断了就停）
        days_in_top20 = 0
        thr_map = thresholds
        for d in reversed(dates_asc):
            r = (by_date.get(d) or {}).get('rank')
            t = thr_map.get(d)
            if r is not None and t is not None and r <= t:
                days_in_top20 += 1
            else:
                break
        # 进出 Top20 的次数（相邻两日跨越门槛）
        crossings = 0
        prev_in = None
        for d in dates_asc:
            r = (by_date.get(d) or {}).get('rank')
            t = thr_map.get(d)
            if r is None or t is None:
                continue
            cur_in = r <= t
            if prev_in is not None and cur_in != prev_in:
                crossings += 1
            prev_in = cur_in

        rows.append({
            'code': code,
            'name': meta.get('name') or '',
            'industry': meta.get('industry') or '',
            # 每日 rank（缺的日子为 None，界面留空）
            'ranks': {d: (by_date.get(d) or {}).get('rank') for d in dates_asc},
            'preds': {d: (by_date.get(d) or {}).get('pred') for d in dates_asc},
            'ff_ok': {d: (by_date.get(d) or {}).get('ff_ok') for d in dates_asc},
            'rank_latest': r_latest,
            'rank_first': r_first,
            # 负数 = 排名上升（更靠前），正数 = 下滑
            'delta': (r_latest - r_first) if (r_latest is not None and r_first is not None) else None,
            'pred_latest': p_latest,
            'pred_delta': (p_latest - p_first) if (p_latest is not None and p_first is not None) else None,
            'days_present': len(by_date),
            'in_top20': (r_latest is not None and thr_latest is not None and r_latest <= thr_latest),
            'threshold_latest': thr_latest,
            # ── rank 衍生 ──
            'rank_mean': rank_mean,
            'rank_std': rank_std,
            'rank_slope': rank_slope,
            'days_in_top20': days_in_top20,
            'top20_crossings': crossings,
            'rank_series_compact': rank_vals,
        })

    # 排序：最新 rank 为准（缺失的排最后）
    rows.sort(key=lambda x: (x['rank_latest'] is None, x['rank_latest'] or 0))

    return {
        'available': True,
        'dates': dates_asc,
        'thresholds': thresholds,
        'items': rows,
        'total': len(rows),
        'note': '仅包含真实存在的决策日期，缺的日期留空（未插值）',
        'source': 'output/sim/decision_*.csv',
    }


def trend_csv(days: int = 5) -> str:
    """把决策追踪导出成 CSV —— 供**因子研究/训练**直接使用。

    ## 为什么提供导出
    董事长 2026-10-18：「你之前提到的排名 rank 这甚至是个不错的因子，
    我会把 rank 加入模型训练」。既然要进训练，软件就该**把整理好的序列直接给出**，
    而不是让人再从零拼一遍。

    ## 版式（宽表，一行一只票）
        code,name,industry,d0..dn(rank),rank_mean,rank_std,rank_slope,
        days_in_top20,top20_crossings,rank_latest,pred_latest,ff_ok_latest

    · 日期列名为 `rank_YYYYMMDD`，缺该日决策则**留空**（不补值 —— 补值会污染训练标签）
    · `rank_slope` 的单位是「每天名次变化」：**负值 = 排名在改善**
    · 全部为**池内排名**，非全市场排名
    """
    import csv as _csv
    import io as _io

    t = decision_trend(days)
    if not t.get('available'):
        return ''
    dates = t['dates']
    items = t['items']

    buf = _io.StringIO()
    w = _csv.writer(buf, lineterminator='\n')
    head = ['code', 'name', 'industry']
    head += [f'rank_{d}' for d in dates]
    head += ['rank_mean', 'rank_std', 'rank_slope',
             'days_in_top20', 'top20_crossings', 'rank_latest',
             'pred_latest', 'ff_ok_latest', 'in_top20_latest']
    w.writerow(head)

    def _fmt(v, nd=6):
        if v is None:
            return ''
        if isinstance(v, float):
            return f'{v:.{nd}f}'
        return v

    for it in items:
        row = [it['code'], it['name'], it['industry']]
        row += ['' if it['ranks'].get(d) is None else int(it['ranks'][d]) for d in dates]
        row += [
            _fmt(it.get('rank_mean'), 3),
            _fmt(it.get('rank_std'), 3),
            _fmt(it.get('rank_slope'), 4),
            it.get('days_in_top20'),
            it.get('top20_crossings'),
            '' if it.get('rank_latest') is None else int(it['rank_latest']),
            _fmt(it.get('pred_latest'), 8),
            '' if it.get('ff_ok') is None else (1 if it['ff_ok'].get(dates[-1]) else 0),
            1 if it.get('in_top20') else 0,
        ]
        w.writerow(row)
    return buf.getvalue()


# ── 因子 IC 检验（rank 与未来收益的相关性）────────────────────────────

def _trading_calendar() -> list[str]:
    """kline_2026 里的交易日（升序）。用于把「决策日 + h 个交易日」映射到真实日期。"""
    import sqlite3
    dbf = os.path.join(ROOT, 'data', 'kline.db')
    if not os.path.isfile(dbf):
        return []
    try:
        con = sqlite3.connect(f'file:{dbf}?mode=ro', uri=True, timeout=20)
        rows = con.execute(
            "SELECT DISTINCT date FROM kline_2026 WHERE date >= '20260101' ORDER BY date"
        ).fetchall()
        con.close()
        return [r[0] for r in rows]
    except Exception:
        return []


def factor_ic(max_h: int = 10) -> dict:
    """**因子 IC 检验**：rank 与「未来 h 个交易日收益」的横截面相关性。

    ## 为什么这么定符号
    因子值取 **`-rank`**（rank 越小 → 因子值越大）。
    于是 **IC > 0 表示「排名越靠前，未来收益越高」= rank 是有效正向因子**；
    IC < 0 表示**短期反转**（排名靠前的反而跌）。
    这样画出来的曲线"在 0 上方 = 好"，比用原始 rank 直观得多。

    ## 严苛的口径（宁缺毋造）
    · 决策日 + h 个交易日**必须有真实价格**才算一个样本，否则该 (日, 持有期) 跳过
    · 同一天至少 `MIN_N` 只有收益数据才计算该日 IC（样本太少的相关性没有意义）
    · 每个持有期汇总：`ic` = 各日 IC 的均值，`icir` = 均值/标准差（稳定性）
    · **可用日期数 < 2 的持有期直接标为不可用**，不硬给一个数

    ## 为什么要强调样本
    当前只有 **6 个决策日**（10-09 ~ 10-16），能算的持有期只有 1~5 日，
    且越长的持有期可用日期越少。**这不是一个可以下结论的样本量** ——
    接口会如实返回 `n_dates`，前端必须显示。
    """
    MIN_N = 10
    dates = list_decisions(30)
    cal = _trading_calendar()
    if not dates or not cal:
        return {'available': False,
                'reason': '缺少决策文件或交易日历',
                'horizons': [], 'by_date': []}
    dates_asc = sorted(dates)
    cal_idx = {d: i for i, d in enumerate(cal)}
    last_cal = cal[-1]

    # 收集信号（rank）
    sig: dict[str, dict[str, float]] = {}
    for d in dates_asc:
        dec = load_decision(d)
        if not dec.get('available'):
            continue
        for it in dec.get('items') or []:
            if it.get('rank') is not None:
                sig.setdefault(it['code'], {})[d] = float(it['rank'])
    codes = set(sig.keys())

    # 一次性取所有需要的价格（决策日 + 未来目标日）
    need_dates = set()
    plans = []          # (decision_date, h, target_date)
    for d in dates_asc:
        i = cal_idx.get(d)
        if i is None:
            continue
        for h in range(1, max_h + 1):
            j = i + h
            if j < len(cal):
                td = cal[j]
                plans.append((d, h, td))
                need_dates.add(d)
                need_dates.add(td)
    px = _klines_on(codes, sorted(need_dates))

    def _corr(pairs: list[tuple[float, float]]) -> float | None:
        n = len(pairs)
        if n < 3:
            return None
        mx = sum(p[0] for p in pairs) / n
        my = sum(p[1] for p in pairs) / n
        sx = (sum((p[0] - mx) ** 2 for p in pairs)) ** 0.5
        sy = (sum((p[1] - my) ** 2 for p in pairs)) ** 0.5
        if not sx or not sy:
            return None
        return sum((p[0] - mx) * (p[1] - my) for p in pairs) / (sx * sy)

    by_date: list[dict] = []
    agg: dict[int, list[float]] = {}
    for d, h, td in plans:
        pairs = []
        for c in codes:
            r = (sig.get(c) or {}).get(d)
            p0 = (px.get(c) or {}).get(d)
            p1 = (px.get(c) or {}).get(td)
            if r is None or not p0 or not p1 or p0 <= 0:
                continue
            pairs.append((-r, p1 / p0 - 1))     # 因子值 = -rank（越大越好）
        if len(pairs) < MIN_N:
            continue
        ic = _corr(pairs)
        if ic is None:
            continue
        by_date.append({
            'decision_date': d, 'h': h, 'target_date': td,
            'ic': round(ic, 4), 'n': len(pairs),
        })
        agg.setdefault(h, []).append(ic)

    horizons = []
    for h in range(1, max_h + 1):
        vals = agg.get(h) or []
        if not vals:
            horizons.append({'h': h, 'available': False, 'n_dates': 0,
                             'ic': None, 'icir': None, 'ic_pos_ratio': None})
            continue
        mean = sum(vals) / len(vals)
        sd = None
        if len(vals) >= 2:
            sd = (sum((v - mean) ** 2 for v in vals) / (len(vals) - 1)) ** 0.5
        horizons.append({
            'h': h,
            'available': len(vals) >= 2,     # 只有 1 天不给"结论级"可用
            'n_dates': len(vals),
            'ic': round(mean, 4),
            # ICIR = 均值/标准差（越大越稳定）；样本太小时仅供参考
            'icir': round(mean / sd, 3) if (sd and sd > 1e-9) else None,
            'ic_pos_ratio': round(sum(1 for v in vals if v > 0) / len(vals), 3),
            'ic_min': round(min(vals), 4),
            'ic_max': round(max(vals), 4),
        })

    usable = [h for h in horizons if h['available']]
    return {
        'available': bool(by_date),
        'reason': None if by_date else (
            '没有足够的「决策日 + 未来价格」样本（当前最多只有 6 个决策日，'
            '更长持有期尚无未来行情）'),
        'precision': {
            'observed_dates': dates_asc,
            'last_price_date': last_cal,
            'decision_days': len(dates_asc),
            'min_n_per_date': MIN_N,
            'max_h': max_h,
        },
        'horizons': horizons,
        'by_date': by_date,
        'best_h': (max(usable, key=lambda x: x['ic'])['h'] if usable else None),
        'note': ('因子值取 -rank，故 **IC>0 = 排名越靠前未来收益越高（正向有效）**，'
                 'IC<0 = 短期反转。样本极小，仅作方向参考，不构成结论。'),
        'source': {'signal': 'output/sim/decision_*.csv', 'price': 'data/kline.db'},
    }


# ── 个股信号演变 + 同期收益对照 ─────────────────────────────────────────

def _klines_on(codes: set[str], dates: list[str]) -> dict:
    """从 classroom 的 kline.db 取指定代码在指定日期的收盘价。

    返回 {code: {date: close}}。**取不到就缺着**（不补值、不用相邻日代替）——
    交易口径里"用错日期的价格"比"没有价格"更危险。
    """
    import sqlite3
    out: dict[str, dict[str, float]] = {}
    dbf = os.path.join(ROOT, 'data', 'kline.db')
    if not os.path.isfile(dbf) or not codes:
        return out
    try:
        con = sqlite3.connect(f'file:{dbf}?mode=ro', uri=True, timeout=20)
        q = ('SELECT code, date, close FROM kline_2026 '
             f"WHERE code IN ({','.join('?' * len(codes))}) "
             f"AND date IN ({','.join('?' * len(dates))})")
        for code, d, close in con.execute(q, (*codes, *dates)):
            if close:
                out.setdefault(code, {})[d] = float(close)
        con.close()
    except Exception:
        return out
    return out


def signal_detail(code: str | None = None, top_n: int = 3) -> dict:
    """**个股信号演变 + 同期收益对照**。

    ## 为什么做这个
    董事长 2026-10-19：「把连续几日名次变化加上，看看**持仓这一支**这几天信号变化怎么样，
    **同期收益最高的那只或几只形态是什么样的**」。

    这其实是「**信号 vs 实际收益**」对照 —— 直接检验 rank/pred 有没有预测力，
    也是给「rank 作为因子」做最朴素的验证。

    ## 口径（必须说清，否则数字会被误读）
    · 观测点 = **有决策文件的交易日**（当前 6 个：10-09/10-12/10-13/10-14/10-15/10-16）
    · 每点信号 = 当日决策的 `rank / pred / ff20 / ff_ok`
    · 每点价格 = **该日收盘价**（来自 `kline.db`）
    · 同期收益 = 末个观测点收盘 ÷ 首个观测点收盘 − 1
    · 取不到价格的标的**剔除并计数**，绝不插值

    ## 不臆造
    目标代码若不在决策里 → 明确说明；价格缺失的日子 → 该点 `close/cum_ret` 留空。
    """
    dates = list_decisions(30)
    if not dates:
        return {'available': False, 'reason': '未找到 decision_*.csv'}
    dates_asc = sorted(dates)

    # 汇总信号
    sig: dict[str, dict[str, dict]] = {}
    for d in dates_asc:
        dec = load_decision(d)
        if not dec.get('available'):
            continue
        for it in dec.get('items') or []:
            sig.setdefault(it['code'], {})[d] = {
                'rank': it.get('rank'), 'pred': it.get('pred'),
                'ff20': it.get('ff20'), 'ff_ok': it.get('ff_ok'),
            }
    if not sig:
        return {'available': False, 'reason': '决策文件都解析失败'}

    codes = set(sig.keys())
    px = _klines_on(codes, dates_asc)
    pool = load_pool(codes)

    # 同期收益（两端都有价才算）
    rets = {}
    for c in codes:
        p = px.get(c) or {}
        a, b = p.get(dates_asc[0]), p.get(dates_asc[-1])
        if a and b and a > 0:
            rets[c] = b / a - 1
    missing_px = len(codes) - len(rets)

    # 目标：默认取持仓
    if not code:
        pos = load_position()
        code = (pos or {}).get('code')
    code = str(code).zfill(6) if code else None

    def _series(c: str) -> list[dict]:
        p = px.get(c) or {}
        base = p.get(dates_asc[0])
        rows = []
        for d in dates_asc:
            s = (sig.get(c) or {}).get(d) or {}
            close = p.get(d)
            cum = (close / base - 1) if (close and base) else None
            rows.append({
                'date': d,
                'rank': s.get('rank'),
                'pred': s.get('pred'),
                'ff20': s.get('ff20'),
                'ff_ok': s.get('ff_ok'),
                'close': close,
                'cum_ret': cum,
            })
        return rows

    target = None
    if code and code in sig:
        target = {
            'code': code,
            'name': (pool.get(code) or {}).get('name') or '',
            'days': _series(code),
            'window_return': rets.get(code),
            'in_decision': True,
        }
    elif code:
        target = {'code': code, 'name': (pool.get(code) or {}).get('name') or '',
                  'days': [], 'window_return': rets.get(code), 'in_decision': False}

    # 同期收益最高的几只（只在有收益数据的里面选）
    ranked = sorted(rets.items(), key=lambda kv: kv[1], reverse=True)
    top = []
    for c, r in ranked[:max(1, top_n)]:
        top.append({
            'code': c,
            'name': (pool.get(c) or {}).get('name') or '',
            'window_return': r,
            'days': _series(c),
        })
    # 垫底的也给一只作对照（判断"信号是否反向"时有用）
    worst = None
    if ranked:
        c, r = ranked[-1]
        worst = {'code': c, 'name': (pool.get(c) or {}).get('name') or '',
                 'window_return': r, 'days': _series(c)}

    vals = sorted(rets.values())
    median_ret = vals[len(vals) // 2] if vals else None

    # ── rank 与同期收益的相关系数（本窗口内"排名靠前是否真的涨得更好"）──
    # 这是最朴素、也最直接的因子有效性检验。样本很小，只作方向性参考。
    pairs = []
    for c, r in rets.items():
        s = sig.get(c) or {}
        latest = max(s.keys()) if s else None
        if latest and s[latest].get('rank') is not None:
            pairs.append((float(s[latest]['rank']), float(r)))
    corr = None
    if len(pairs) >= 5:
        n = len(pairs)
        mx = sum(p[0] for p in pairs) / n
        my = sum(p[1] for p in pairs) / n
        sx = (sum((p[0] - mx) ** 2 for p in pairs)) ** 0.5
        sy = (sum((p[1] - my) ** 2 for p in pairs)) ** 0.5
        if sx and sy:
            corr = sum((p[0] - mx) * (p[1] - my) for p in pairs) / (sx * sy)

    return {
        'available': True,
        'window': {'start': dates_asc[0], 'end': dates_asc[-1], 'days': len(dates_asc)},
        'dates': dates_asc,
        'target': target,
        'top': top,
        'worst': worst,
        'pool_stats': {
            'n': len(codes),
            'with_price': len(rets),
            'missing_price': missing_px,
            'up': sum(1 for v in rets.values() if v > 0),
            'down': sum(1 for v in rets.values() if v < 0),
            'median_return': median_ret,
            'best': max(rets.values()) if rets else None,
            'worst': min(rets.values()) if rets else None,
            # rank（数值越小=排名越靠前）与收益的相关系数：
            #   **负相关 = 排名靠前的涨得更好（rank 有正向预测力）**
            #   **正相关 = 排名靠前的反而跌得更多（短期反转）**
            'rank_return_corr': corr,
            'corr_n': len(pairs),
        },
        'note': ('观测点=有决策文件的交易日；价格取当日收盘；'
                 '取不到价格的标的已剔除（不插值）'),
        'source': {'signal': 'output/sim/decision_*.csv', 'price': 'data/kline.db'},
    }


# ── 今日行动卡（决策 + 排雷 + 硬约束 → 一份可执行结论）──────────────────

# 策略硬约束（来自 AUTO_LOG 头部，逐条可核）
HARD_LIMITS = {
    'max_single_order': 4000,     # 单笔 ≤ 4000 元
    'max_buy_per_day': 1,         # 每日 ≤ 1 买
    'max_sell_per_day': 1,        # 每日 ≤ 1 卖
    'main_board_only': True,      # 只主板
    'require_pass': True,         # 只买 PASS
    'no_margin': True,            # 不融资融券
}


def _risk_on_or_after(date8: str | None) -> dict:
    """取**决策日当天或之后**的排雷结果。

    为什么不能直接用"最新一份"：排雷文件按运行时刻命名（`risk_check_YYYYMMDD_HHMM`），
    用最新一份可能来自**更晚的日期**，与决策日不匹配时会得出错误结论。
    这里按日期过滤，取决策日及之后的最新一份（排雷结论对个股有持续性）。
    """
    files = glob.glob(os.path.join(output_dir(), 'risk_check_*.json'))
    if not files:
        return {'available': False, 'by_code': {}, 'reason': '未找到 risk_check_*.json'}

    def _date_of(p: str) -> str:
        m = re.search(r'risk_check_(\d{8})_', os.path.basename(p))
        return m.group(1) if m else ''

    usable = [p for p in files if not date8 or _date_of(p) >= date8]
    if not usable:
        return {'available': False, 'by_code': {},
                'reason': f'没有 {date8} 及之后的排雷记录（最早可用的是更早的）'}
    path = max(usable, key=os.path.getmtime)
    j = _read_json(path)
    if not isinstance(j, list):
        return {'available': False, 'by_code': {}, 'reason': '排雷文件内容不是数组'}
    by_code = {}
    for it in j:
        c = str(it.get('code') or '').strip()
        if c:
            by_code[c] = {
                'level': it.get('level') or 'UNKNOWN',
                'name': it.get('name') or '',
                'flags': it.get('flags') or [],
                'reds': it.get('reds') or [],
                'yels': it.get('yels') or [],
                'ann_total': it.get('ann_total'),
                'fin': it.get('fin'),
            }
    m = re.search(r'risk_check_(\d{8})_(\d{4})\.json$', os.path.basename(path))
    ts = f'{m.group(1)} {m.group(2)[:2]}:{m.group(2)[2:]}' if m else None
    return {'available': True, 'ts': ts, 'file': os.path.basename(path),
            'risk_date': _date_of(path), 'by_code': by_code, 'count': len(by_code)}


def _trading_calendar() -> list[str]:
    """交易日历（升序）。优先 classroom 的 kline_2026（每天由 SC-UpdateNow 更新）。"""
    import sqlite3
    dbf = os.path.join(ROOT, 'data', 'kline.db')
    if not os.path.isfile(dbf):
        return []
    try:
        con = sqlite3.connect(f'file:{dbf}?mode=ro', uri=True, timeout=20)
        rows = con.execute(
            "SELECT DISTINCT date FROM kline_2026 WHERE date >= '20260101' ORDER BY date"
        ).fetchall()
        con.close()
        return [r[0] for r in rows]
    except Exception:
        return []


def _prev_trading_day(cal: list[str], d: str) -> str | None:
    """交易日历里 d 之前的一个交易日。"""
    prev = None
    for x in cal:
        if x >= d:
            break
        prev = x
    return prev


def pipeline_health() -> dict:
    """**盘前闸门** —— 判断"今天该有的输入是否齐备"，缺什么直接指出来。

    ## 为什么需要
    2026-10-19 实测：Proma 盘前任务 **09:18 未触发**，但页面上**没有任何提示**
    （行动卡照常显示"今日无需操作"，看起来一切正常）。
    真实情况是：决策/排雷还是昨天甚至更早的产物 —— **"静默用旧数据"比报错更危险**。

    ## 判据（都基于真实交易日历，不靠自然日）
    1. **决策是否为"该有的那一天"**：策略用**上一交易日收盘**生成决策，
       所以今天应存在 `decision_<上一交易日>.csv`。
       若最新决策日期**早于**该日 → 陈旧（`decision_lag > 0`）。
    2. **排雷是否在决策之后跑过**：`risk_check_*.json` 的日期应 ≥ 决策日期。
    3 **账户快照**是否可读（供参考，不影响决策链）。
    """
    cal = _trading_calendar()
    dates = list_decisions(30)
    if not cal or not dates:
        return {
            'ok': False,
            'reason': '缺少交易日历或决策文件',
            'calendar_ok': bool(cal),
            'decisions_ok': bool(dates),
        }

    latest_cal = cal[-1]
    expected = _prev_trading_day(cal, latest_cal) or latest_cal
    actual = max(dates)

    # 落后多少个交易日（actual 比 expected 旧几天）
    def _lag(a: str, e: str) -> int:
        return sum(1 for x in cal if a < x <= e)

    decision_lag = _lag(actual, expected)

    risk = _risk_on_or_after(None)
    risk_date = risk.get('risk_date') if risk.get('available') else None
    risk_ok = bool(risk_date and risk_date >= actual)

    return {
        'ok': decision_lag == 0 and risk_ok,
        'today': None,                      # 由前端显示本机日期，后端不猜时区
        'latest_trading_day': latest_cal,
        'expected_decision_date': expected,  # 今天"应有"的决策日
        'actual_decision_date': actual,      # 实际最新的决策日
        'decision_lag': decision_lag,
        'decision_ok': decision_lag == 0,
        'risk_date': risk_date,
        'risk_ok': risk_ok,
        'risk_stale_days': (_lag(risk_date, latest_cal) if risk_date else None),
        'checked_at': None,
    }


def action_plan() -> dict:
    """**今日行动卡** —— 把「决策 + 排雷 + 硬约束」合成一份可执行结论。

    ## 它回答的问题
    盘前你只想知道三件事：**今天买什么 / 卖什么 / 为什么**。
    但答案散落在三个文件（decision CSV、risk_check JSON、AUTO_LOG）里，
    还得自己套一遍硬约束（只主板、只买 PASS、单笔≤4000、可用资金够不够）。

    这个函数把这些**一次性算完并给出理由链**，每条结论都能追到证据。

    ## 纪律
    1. **不臆造**：任何输入缺失就标 `ready=false` 并说明缺什么，绝不猜结论。
    2. **可追溯**：每个输入都带文件与时间戳（`evidence`）。
    3. **不代替下单**：只给"能不能做"，不执行任何交易动作。
    4. **买入候选按策略口径推导**：`ff_ok=True`（FF 低于中位数）里 rank 最靠前的 ——
       这与 `daily_decision.py` 的「FF<=中位数 池中 pred 最高」一致（实测对得上）。
    """
    dec = load_decision()          # 最新一份决策（= 今天用来交易的）
    position = load_position()
    risk = _risk_on_or_after(dec.get('date')) if dec.get('available') else {
        'available': False, 'by_code': {}, 'reason': '无决策'}

    ev = {
        'decision': {'file': dec.get('source'), 'date': dec.get('date'),
                     'available': bool(dec.get('available'))},
        'risk': {'file': risk.get('file'), 'ts': risk.get('ts'),
                 'available': bool(risk.get('available')),
                 'count': risk.get('count')},
        'position': {'source': (position or {}).get('source'),
                     'available': bool(position)},
    }

    if not dec.get('available'):
        return {
            'ready': False,
            'reason': dec.get('reason') or '没有可用的决策文件',
            'evidence': ev,
            'limits': HARD_LIMITS,
            'buy': None, 'holding': None, 'summary': None,
        }

    items = dec.get('items') or []
    by_code = {x['code']: x for x in items}
    risk_by = risk.get('by_code') or {}
    pool = load_pool({x['code'] for x in items})
    threshold = max(1, int(round(len(items) * 0.2)))

    # ── 买入候选：ff_ok=True 中 rank 最靠前的（= FF 低于中位数里 pred 最高）──
    cand = next((x for x in items if x.get('ff_ok')), None)
    buy = None
    if cand:
        code = cand['code']
        r = risk_by.get(code) or {}
        lvl = r.get('level')
        bb = board_of(code)
        blockers = []
        if lvl is None:
            blockers.append('未排雷（该查却没记录）')
        elif lvl != 'PASS':
            blockers.append(f'排雷 {lvl}')
            if r.get('reds'):
                blockers.append('· ' + str(r['reds'][0])[:40])
        if bb != Board.MAIN:
            blockers.append(f'非主板（{BOARD_CN[bb]}）')
        buy = {
            'code': code,
            'name': (pool.get(code) or {}).get('name') or (r.get('name') or ''),
            'rank': cand.get('rank'),
            'pred': cand.get('pred'),
            'ff20': cand.get('ff20'),
            'ff_ok': bool(cand.get('ff_ok')),
            'board': bb,
            'board_cn': BOARD_CN[bb],
            'risk_level': lvl,
            'risk_flags': r.get('flags') or [],
            'risk_reds': r.get('reds') or [],
            'blockers': blockers,
            'can_buy': not blockers,
            'pure_model_top1': items[0]['code'] if items else None,
        }

    # ── 持仓判定：卖出条件是否触发 ──
    holding = None
    if position and position.get('code'):
        code = position['code']
        p = by_code.get(code)
        r = risk_by.get(code) or {}
        lvl = r.get('level')
        rank = (p or {}).get('rank')
        ff_ok = (p or {}).get('ff_ok')
        in_top20 = isinstance(rank, (int, float)) and rank <= threshold
        sell_reasons = []
        if p is None:
            sell_reasons.append('不在当日决策中（数据缺失，需人工确认）')
        else:
            if not in_top20:
                sell_reasons.append(f'跌出 Top20%（rank {int(rank)} > {threshold}）')
            # ⚠️ 语义方向必须对齐策略脚本（这里踩过一次，会误发卖出信号）：
            #   `daily_decision.py` L85  `ff_ok = ff20 <= median`
            #     → **ff_ok=True 表示「FF 低于中位数」= 资金流**未**转好**
            #   L124  `低于中位数: ✓ if ff_ok else ✗（资金流转好→卖出信号）`
            #   L130  `if not ff_ok: reasons.append('FF转好止盈')`
            #   ⇒ **卖出条件是 ff_ok == False**（FF 高于中位数 = 资金流转好）
            # 我曾写成 `if ff_ok: 卖出`，方向完全反了 → 会把"该持有"报成"该卖出"。
            if not ff_ok:
                sell_reasons.append('FF 转好（高于中位数）→ 止盈信号')
        holding = {
            'code': code,
            'name': (pool.get(code) or {}).get('name') or position.get('name') or '',
            'qty': position.get('qty'),
            'cost': position.get('cost'),
            'rank': rank,
            'threshold': threshold,
            'in_top20': in_top20,
            'ff_ok': ff_ok,
            'ff20': (p or {}).get('ff20'),
            'risk_level': lvl,
            'sell_triggers': sell_reasons,
            'should_sell': bool(sell_reasons),
            'verdict': '卖出' if sell_reasons else '持有',
        }

    # ── 硬约束与资金校验 ──
    est = account_estimate()
    cash = est.get('cash') if est.get('available') else None
    one_lot_cost = None
    if buy and buy.get('code'):
        px = None
        try:
            con = None  # 价格从决策侧拿不到，用 kline 最新收盘估算
            import sqlite3
            dbf = os.path.join(ROOT, 'data', 'kline.db')
            if os.path.isfile(dbf):
                con = sqlite3.connect(f'file:{dbf}?mode=ro', uri=True, timeout=10)
                row = con.execute(
                    'SELECT close FROM kline_2026 WHERE code=? ORDER BY date DESC LIMIT 1',
                    (buy['code'],)).fetchone()
                px = float(row[0]) if row and row[0] else None
                con.close()
        except Exception:
            px = None
        if px:
            one_lot_cost = round(px * 100, 2)
    constraints = {
        'cash': cash,
        'one_lot_cost': one_lot_cost,
        'afford_one_lot': (None if (cash is None or one_lot_cost is None)
                           else cash >= one_lot_cost),
        'limits': HARD_LIMITS,
    }

    # 资金不足也作为买入阻塞项（放在排雷之后，说明是"钱的问题"而非"标的的问题"）
    if buy is not None and constraints['afford_one_lot'] is False:
        buy['blockers'].append(
            f'可用资金不足一手（{cash:.2f} < {one_lot_cost:.2f}）')
        buy['can_buy'] = False

    # ── 「非空仓不触发买入」──
    # 策略是**单仓轮动**：已有持仓且未触发卖出时不买入（AUTO_LOG 原话：
    # 「续持不卖 + **非空仓不触发买入**」）。这是规则层面的约束，
    # 不是"标的不好" —— 必须单独说明，否则会让人以为换个标的就能买。
    # 实测踩过：第一版只列排雷/主板/资金，漏了这条，与策略当天"今日无调仓"的结论对不上。
    buy_triggered = True
    buy_trigger_reason = None
    if holding and holding.get('should_sell') is False:
        buy_triggered = False
        buy_trigger_reason = '当前已持仓且未触发卖出 → 策略为单仓轮动，「非空仓不触发买入」'
    elif holding and holding.get('should_sell') is True:
        buy_trigger_reason = '持仓已触发卖出，卖出后可按规则换仓（同一交易日买入需满足每日次数限制）'

    # ── 汇总结论 ──
    parts = []
    if buy_triggered:
        if buy:
            parts.append(f"买入候选 {buy['code']} {buy['name']}"
                         + ('' if buy['can_buy'] else f"（不可买：{'；'.join(buy['blockers'])}）"))
        else:
            parts.append('无买入候选（当日无 ff_ok 标的）')
    else:
        parts.append('今日不触发买入（已持仓未卖出，单仓轮动）')
    if holding:
        parts.append(f"持仓 {holding['code']} {holding['verdict']}"
                     + ('' if holding['verdict'] == '持有'
                        else f"（触发：{'；'.join(holding['sell_triggers'])}）"))
    else:
        parts.append('当前空仓')

    return {
        'ready': True,
        'decision_date': dec.get('date'),
        'threshold': threshold,
        'buy': buy,
        'buy_triggered': buy_triggered,
        'buy_trigger_reason': buy_trigger_reason,
        'holding': holding,
        'constraints': constraints,
        'summary': ' · '.join(parts),
        # 是否真的需要动手：买入被触发且可买，或持仓需卖出
        'actionable': bool((buy_triggered and buy and buy.get('can_buy'))
                           or (holding and holding.get('should_sell'))),
        'evidence': ev,
        # 盘前闸门：输入是否齐备（决策/排雷是否是该有的那一天）
        'health': pipeline_health(),
        'note': '仅供决策参考，不代替下单；任何交易动作需人工执行',
    }


# ── 组装给前端的一份完整视图 ───────────────────────────────────────────

def strategy_picks(date8: str | None = None) -> dict:
    """把「决策 + 排雷 + 持仓上下文」合成一份前端可直接渲染的数据。

    关键：**每条候选都带上排雷结论**，并给出 `buyable` ——
    否则用户会看到"策略 Rank1 看好、但实际不可买"的标的（如科创板无权限、REJECT）。
    """
    dec = load_decision(date8)
    risk = latest_risk_check()
    pos = load_position()

    if not dec.get('available'):
        return {
            'available': False,
            'reason': dec.get('reason'),
            'date': dec.get('date'),
            'pool': {**pool_info(None), 'ranked': 0, 'scope_note': 'rank 为策略池内排名，非全市场排名'},
            'risk': {'available': risk.get('available'), 'ts': risk.get('ts'), 'reason': risk.get('reason')},
            'items': [],
            'position': pos,
        }

    by_code = risk.get('by_code') or {}
    items = []
    for it in dec['items']:
        r = by_code.get(it['code'])
        # ⚠️ 关键语义区分（这里踩过一次）：
        #   排雷只跑 TopN（实测 --from-decision --top 15），**不是全 100 池**。
        #   所以对未覆盖的标的：
        #     · 若在"被排雷深度"之内 → 真的没记录 = UNKNOWN（异常，值得注意）
        #     · 若在深度之外       → **未排雷**（正常，程序根本没跑它）
        #   把两者都写成 UNKNOWN 会让 100 条里 97 条显示"未知"，既噪音又误导。
        level = (r or {}).get('level')
        bb = board_of(it['code'])
        item = {
            **it,
            'board': bb,
            'board_cn': BOARD_CN[bb],
            'is_main_board': bb == Board.MAIN,
            'risk_level': level or None,
            'risk_flags': (r or {}).get('flags') or [],
            'risk_reds': (r or {}).get('reds') or [],
            'risk_yels': (r or {}).get('yels') or [],
            'ann_total': (r or {}).get('ann_total'),
        }
        items.append(item)

    # 被排雷的深度：pali 的 `--from-decision --top N`，用显式配置（见 RISK_TOP_N）
    depth = RISK_TOP_N

    for it in items:
        ranked_in_depth = isinstance(it.get('rank'), (int, float)) and it['rank'] <= depth
        if not it['risk_level']:
            it['risk_level'] = 'UNKNOWN' if ranked_in_depth else 'NOT_CHECKED'
            it['risk_level_cn'] = '未知（该查却没记录）' if ranked_in_depth else '未排雷'
        else:
            it['risk_level_cn'] = {'PASS': '通过', 'CAUTION': '警示', 'REJECT': '否决'}.get(it['risk_level'], it['risk_level'])
        # 策略硬约束：只主板 + 只买 PASS（其它一律不可买）
        reasons = []
        if it['risk_level'] != 'PASS':
            reasons.append(it['risk_level_cn'])
        if not it['is_main_board']:
            reasons.append(f"非主板（{it['board_cn']}）")
        it['blocked_by'] = reasons
        it['buyable'] = not reasons

    # 持仓的池内排名（用同一份决策即可得出，无需再查库）
    #
    # Top20% 门槛必须**显式算出来并返回**，不要只在两边各写一遍：
    #   · 分母用 `len(items)`（实际被打分的只数），**不是池大小** ——
    #     因为数据不全的票会被 daily_decision 跳过，两者可能不等（扩池后更明显）
    #   · 扩池后门槛会自动变大（200 池 → 40），前端据此显示即可，**不要写死 20**
    top20_threshold = max(1, int(round(len(items) * 0.2)))

    position_ctx = None
    if pos:
        code = pos.get('code')
        if code:
            hit = next((x for x in items if x['code'] == code), None)
            rk = (hit or {}).get('rank')
            position_ctx = {
                **pos,
                'name': pos.get('name') or ((hit or {}).get('name') or ''),
                'rank': rk,
                'pred': (hit or {}).get('pred'),
                # 策略卖出条件：跌出 Top20%（rank > 门槛）或 FF 转好
                'in_top20': (isinstance(rk, (int, float)) and rk <= top20_threshold),
                'top20_threshold': top20_threshold,
                # 持仓不在当日决策里（例如已清仓或数据缺失）→ 明确区分
                'in_decision': hit is not None,
            }
        else:
            position_ctx = {**pos, 'rank': None, 'pred': None,
                            'in_top20': None, 'top20_threshold': top20_threshold,
                            'in_decision': None}

    pinfo = pool_info(dec.get('codes'))
    return {
        'available': True,
        'date': dec['date'],
        'source': dec.get('source'),
        'total': dec.get('total'),
        # ── 池边界（扩池后自动变化，前端不得写死）──
        'pool': {
            **pinfo,
            # 池大小 vs 实际被打分的只数：两者可能不等（数据不全的票会被跳过）
            'pool_size': pinfo.get('size'),
            'ranked': len(items),
            'skipped': max(0, (pinfo.get('size') or 0) - len(items)),
            # rank 是**池内排名**，不是全市场排名 —— 必须让界面能说清楚
            'scope_note': 'rank 为策略池内排名，非全市场排名',
        },
        'top20_threshold': top20_threshold,
        'risk': {'available': risk.get('available'), 'ts': risk.get('ts'),
                 'reason': risk.get('reason'), 'checked': len(by_code), 'depth': depth},
        'items': items,
        'buyable_count': sum(1 for x in items if x['buyable']),
        'position': position_ctx,
        'summary': strategy_summary(),
    }
