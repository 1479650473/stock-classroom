# -*- coding: utf-8 -*-
"""影子实盘：**真实收盘价 + 纸面成交**，逐日重估并落 ``shadow_run``（Q4）。

边界（安全红线）：

1. 行情源 **只读**：``data/kline.db`` 用 URI ``mode=ro`` 打开，并
   ``PRAGMA query_only=ON``；本模块没有任何写行情库的语句，也不建 sidecar
   （WAL 语义见 :func:`_open_readonly`，与 ``backend/mcp_server/tools.py`` 同策略）。
2. 交易仍然只发生在纸面上（``PaperAccount`` 的 intent + fill），**没有券商调用**。
3. 只对 ``state='shadow'`` 的 book 运行（``book_not_shadow``）。
4. 缺价 **整日不落账**：任一需要的 code 在当日没有收盘价 → ``missing_price``，
   不猜、不 fallback 到其它日期，也不产生任何成交/净值行。

表结构（``shadow_run``）：``book, trade_date, status, nav_fen, ret, prices_json,
fills_count, error, created_at``。缺价/异常的日子由 :func:`run_shadow_range`
记 ``status='failed'`` 并继续（``stop_on_error=True`` 时抛出）。

已知简化：不做涨跌停/停牌/T+1/公司行为校验（撮合语义在工作台引擎），
也不做行情质量过滤（指数污染的兜底在 ``backend/strategy`` 侧）。
"""
from __future__ import annotations

import json
import logging
import os
import sqlite3
from decimal import Decimal, ROUND_DOWN
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from . import util
from .audit import AuditLog
from .db import normalize_book
from .errors import (
    BookNotShadowError,
    CompanyError,
    MissingPriceError,
    PriceSourceError,
    ValidationError,
)
from .models import ShadowRange, ShadowRun
from .money import ZERO, fen_to_money, to_decimal, to_fen
from .paper import LOT, PaperAccount, normalize_code

LOGGER = logging.getLogger(__name__)

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_KLINE_DB = REPO_ROOT / "data" / "kline.db"
KLINE_ENV = "SC_KLINE_DB"
TABLE_TEMPLATE = "kline_{year}"
SHADOW_BOOK_STATE = "shadow"
#: 单条 SQL 的 IN(...) 参数上限（SQLite 默认 999，留余量）。
MAX_QUERY_CODES = 500
#: 集合价金额比较的容差（分），避免 Decimal 尾差把可负担的买单判死。
_CASH_EPSILON = Decimal("0.0001")


# ── 只读行情源 ──
class RealPrices:
    """``data/kline.db`` 的只读视图（按年份分表）。

    - 表名：``kline_<year>``（如 ``kline_2026``）；日期列是 ``TEXT`` 的
      ``YYYYMMDD``（实测 schema，2026-11-03 探测），按该格式绑定参数走主键索引；
    - 找不到表/行/非法收盘价 → 该 code **缺价**（不出现在返回值里），
      绝不 fallback 到其它日期或其它表；
    - 打开策略（与 ``backend/mcp_server/tools.py`` 一致）：

      * 非 WAL / 空 WAL：``mode=ro&immutable=1``，不创建也不读取任何 sidecar；
      * 非空 WAL：必须已有 ``-shm``，用 ``mode=ro``（读 wal 才能拿到最新数据）。
    """

    def __init__(
        self,
        path: str | os.PathLike[str] | None = None,
        *,
        timeout: float = 10.0,
    ) -> None:
        raw = path
        if raw is None:
            raw = os.environ.get(KLINE_ENV) or DEFAULT_KLINE_DB
        self.path = Path(raw).expanduser().absolute()
        if not isinstance(timeout, (int, float)) or isinstance(timeout, bool):
            raise ValidationError("timeout 必须是数字", detail={"field": "timeout"})
        if float(timeout) <= 0:
            raise ValidationError("timeout 必须大于 0", detail={"field": "timeout"})
        self.timeout = float(timeout)
        self._closed = False
        self._con = _open_readonly(self.path, self.timeout)

    # ── 生命周期 ──
    @property
    def connection(self) -> sqlite3.Connection:
        """只读连接（``PRAGMA query_only=ON``）；**不要**用它写任何东西。"""
        self._ensure_open()
        return self._con

    def _ensure_open(self) -> None:
        if self._closed:
            raise PriceSourceError(
                "行情源已关闭", detail={"path": str(self.path)}
            )

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self._con.close()
        except sqlite3.Error:  # pragma: no cover - 关闭时兜底
            pass

    def __enter__(self) -> "RealPrices":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def __repr__(self) -> str:  # pragma: no cover - 调试用
        return f"RealPrices({str(self.path)!r})"

    # ── 查询 ──
    def table_name(self, trade_date: object) -> str:
        """``2026-11-02`` / ``20261102`` → ``kline_2026``。"""
        return TABLE_TEMPLATE.format(year=util.to_date(trade_date)[:4])

    def has_table(self, table: object) -> bool:
        self._ensure_open()
        name = util.require_text(table, "table", max_len=64)
        row = self._con.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)
        ).fetchone()
        return row is not None

    def close_prices(
        self, codes: Iterable[object], trade_date: object
    ) -> dict[str, Decimal]:
        """取 ``codes`` 在 ``trade_date`` 的真实收盘价（缺价的不出现在结果里）。"""
        self._ensure_open()
        date_text = util.to_date(trade_date)
        compact = date_text.replace("-", "")
        table = self.table_name(date_text)
        wanted = _unique_codes(codes)
        if not wanted:
            return {}
        if not self.has_table(table):
            LOGGER.debug("行情库缺少年份表 %s（按缺价处理）: %s", table, self.path)
            return {}

        found: dict[str, Decimal] = {}
        for start in range(0, len(wanted), MAX_QUERY_CODES):
            chunk = wanted[start : start + MAX_QUERY_CODES]
            placeholders = ",".join("?" * len(chunk))
            rows = self._con.execute(
                f"SELECT code, close FROM {table} WHERE date = ? "
                f"AND code IN ({placeholders})",
                (compact, *chunk),
            ).fetchall()
            for row in rows:
                code = str(row["code"])
                price = _close_to_price(row["close"])
                if price is None:
                    continue
                found[code] = price
        return found


def _open_readonly(path: Path, timeout: float) -> sqlite3.Connection:
    """只读打开 SQLite；不创建 ``-wal``/``-shm``/``-journal``，也不执行写语句。"""
    if not path.exists():
        raise PriceSourceError(
            f"行情库不存在: {path}",
            detail={"path": str(path), "hint": f"可用 {KLINE_ENV} 覆盖"},
        )
    wal_path = Path(str(path) + "-wal")
    shm_path = Path(str(path) + "-shm")
    journal_path = Path(str(path) + "-journal")
    uri = path.resolve().as_uri()

    def _size(candidate: Path) -> int:
        try:
            return candidate.stat().st_size
        except OSError:
            return 0

    if _db_header_is_wal(path):
        if _size(wal_path) > 0:
            if not shm_path.exists():
                raise PriceSourceError(
                    "检测到非空 WAL 但缺少 -shm；为避免在行情目录创建 sidecar，拒绝打开",
                    detail={"path": str(path)},
                )
            uri += "?mode=ro"
        else:
            uri += "?mode=ro&immutable=1"
    elif journal_path.exists():
        if _size(journal_path) > 0:
            raise PriceSourceError(
                "检测到非空回滚日志（-journal）；为避免写行情目录，拒绝打开",
                detail={"path": str(path)},
            )
        uri += "?mode=ro&immutable=1"
    else:
        uri += "?mode=ro"

    try:
        con = sqlite3.connect(uri, uri=True, timeout=float(timeout))
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA query_only = ON")
        con.execute(f"PRAGMA busy_timeout = {int(float(timeout) * 1000)}")
    except sqlite3.Error as exc:
        raise PriceSourceError(
            f"只读打开行情库失败: {path}",
            detail={"path": str(path), "error": str(exc)},
        ) from exc
    return con


def _db_header_is_wal(path: Path) -> bool:
    """读 SQLite 文件头判断是否 WAL（不打开数据库，不产生 sidecar）。"""
    try:
        with path.open("rb") as handle:
            header = handle.read(20)
    except OSError:
        return False
    # 偏移 18/19：write/read format version；2 = WAL，1 = legacy rollback。
    return len(header) >= 20 and header[18] == 2


# ── 单日 ──
def run_shadow_day(
    db,
    book: object,
    trade_date: object,
    weights: Mapping[object, object] | None = None,
    codes: Sequence[object] = (),
    *,
    actor: object = "shadow",
    prices: object = None,
    paper: PaperAccount | None = None,
) -> ShadowRun:
    """跑一天影子实盘：读真实收盘价 →（可选）调仓 → EOD 重估 → 写 ``shadow_run``。

    - ``weights``：**完整**目标权重（``code → 0..1``，合计 ≤ 1，不允许杠杆）；
      ``None`` 表示只做当日重估不调仓；不在 ``weights`` 里的持仓会被卖到 0
      （显式 ``0`` 等价），避免漏传 code 时留下旧仓位；
    - ``codes``：额外需要取价的代码（观察池），不产生成交；
    - ``prices``：``None`` 用 :class:`RealPrices`；也可传 ``{code: price}`` 或任何
      带 ``close_prices(codes, trade_date)`` 的对象（测试/离线用）；
    - 缺价 → ``missing_price``，**不产生成交、不写净值行**；
    - 事件：``paper.end_of_day`` 的 ``account-paper`` eod 事件照常发（扁平格式）。
    """
    book_id = normalize_book(book)
    info = db.require_book(book_id)
    if info["state"] != SHADOW_BOOK_STATE:
        raise BookNotShadowError(
            f"book {book_id} 状态为 {info['state']}，只有 shadow 簿能跑影子实盘",
            detail={"book": book_id, "state": info["state"]},
        )
    date_text = util.to_date(trade_date)
    actor_text = util.require_text(actor if actor is not None else "shadow", "actor", max_len=200)
    paper_account = paper if paper is not None else PaperAccount(db)
    paper_account.require_account(book_id)
    weights_map = _normalize_weights(weights) if weights is not None else None
    extra_codes = _unique_codes(codes)

    held = _held_positions(db, book_id)
    required = sorted(set(held) | set(weights_map or {}) | set(extra_codes))

    own_source = prices is None
    source = _resolve_price_source(prices)
    try:
        if isinstance(source, Mapping):
            close_prices = {
                normalize_code(code): _close_to_price(value)
                for code, value in source.items()
            }
            close_prices = {
                code: price for code, price in close_prices.items() if price is not None
            }
        else:
            close_prices = source.close_prices(required, date_text) if required else {}
    finally:
        # 自己开的行情源自己关（调用方传入的由调用方负责）。
        if own_source and hasattr(source, "close"):
            source.close()
    close_prices = {code: close_prices[code] for code in required if code in close_prices}
    missing = [code for code in required if code not in close_prices]
    if missing:
        raise MissingPriceError(
            f"{date_text} 缺少收盘价: {', '.join(missing)}",
            detail={
                "book": book_id,
                "trade_date": date_text,
                "missing": missing,
                "table": TABLE_TEMPLATE.format(year=date_text[:4]),
            },
        )

    at = _at(date_text, "15:00:00")
    fills: list[str] = []
    skipped: list[str] = []
    with db.transaction():
        # 事务内重读持仓：取价期间若有并发成交，新代码可能没有收盘价 → 按缺价处理，
        # 绝不用旧持仓/旧价差去凑一笔成交。
        held = _held_positions(db, book_id)
        unprepared = [code for code in held if code not in close_prices]
        if unprepared:
            raise MissingPriceError(
                f"{date_text} 持仓在取价期间发生变化，缺价: {', '.join(unprepared)}",
                detail={
                    "book": book_id,
                    "trade_date": date_text,
                    "missing": unprepared,
                    "reason": "position_changed",
                },
            )
        base_nav = paper_account.get_account(book_id).cash + sum(
            (close_prices[code] * Decimal(qty) for code, qty in held.items()), ZERO
        )
        if weights_map is not None:
            fills, skipped = _rebalance(
                paper_account,
                book_id,
                date_text,
                weights_map,
                close_prices,
                held,
                base_nav,
                actor_text,
                at,
            )
        report = paper_account.end_of_day(
            book_id,
            date_text,
            close_prices,
            actor=actor_text,
            at=_at(date_text, "15:05:00"),
        )
        now = util.now_iso()
        _write_ok_row(
            db, book_id, date_text, report.nav, report.ret, close_prices, len(fills), now
        )
        AuditLog(db).append(
            actor_text,
            "shadow_day_booked",
            "shadow_run",
            f"{book_id}:{date_text}",
            {
                "book": book_id,
                "trade_date": date_text,
                "nav_fen": to_fen(report.nav, "nav"),
                "ret": format(report.ret, "f"),
                "fills_count": len(fills),
                "codes": required,
                "skipped": skipped,
                "prices": {
                    code: format(price, "f") for code, price in close_prices.items()
                },
            },
        )
    return ShadowRun(
        book=book_id,
        trade_date=date_text,
        status="ok",
        nav=report.nav,
        ret=report.ret,
        prices=dict(close_prices),
        fills_count=len(fills),
        error="",
        created_at=now,
        fills=tuple(fills),
        skipped=tuple(skipped),
    )


def _rebalance(
    paper: PaperAccount,
    book_id: str,
    trade_date: str,
    weights: Mapping[str, Decimal],
    prices: Mapping[str, Decimal],
    held: Mapping[str, int],
    base_nav: Decimal,
    actor: str,
    at: str,
) -> tuple[list[str], list[str]]:
    """按目标权重建/调仓（先卖后买；买单受现金约束，买不起的按手数递减）。

    ``weights`` 是**完整的目标组合**：不在 ``weights`` 里的持仓会被卖到 0
    （显式 ``0`` 等价）。这样影子簿不会因为漏传一个 code 而悄悄留着旧仓位。
    """
    orders: list[tuple[str, str, int]] = []
    for code in sorted(set(weights) | set(held)):
        price = prices[code]
        target_value = base_nav * weights.get(code, ZERO)
        target_qty = _target_qty(target_value, price)
        delta = target_qty - int(held.get(code, 0))
        if delta >= LOT:
            orders.append((code, "buy", delta))
        elif delta <= -LOT:
            orders.append((code, "sell", -delta))

    fills: list[str] = []
    skipped: list[str] = []
    for code, side, qty in (item for item in orders if item[1] == "sell"):
        fills.append(_execute(paper, book_id, trade_date, code, side, qty, prices[code], actor, at))

    available = paper.get_account(book_id).cash
    spent = ZERO
    for code, side, qty in (item for item in orders if item[1] == "buy"):
        price = prices[code]
        while qty > 0:
            cost = price * Decimal(qty) + _buy_fees(paper, qty, price)
            if cost <= available - spent + _CASH_EPSILON:
                break
            qty -= LOT
        if qty <= 0:
            skipped.append(code)
            LOGGER.warning(
                "shadow %s %s: 现金不足，跳过买入 %s", book_id, trade_date, code
            )
            continue
        fills.append(_execute(paper, book_id, trade_date, code, side, qty, price, actor, at))
        spent += price * Decimal(qty) + _buy_fees(paper, qty, price)
    return fills, skipped


def _execute(
    paper: PaperAccount,
    book_id: str,
    trade_date: str,
    code: str,
    side: str,
    qty: int,
    price: Decimal,
    actor: str,
    at: str,
) -> str:
    """提交并执行一笔影子成交（同一天同参数幂等，重跑不会重复记账）。"""
    key = f"shadow:{trade_date}:{code}:{side}:{qty}"
    intent = paper.submit_intent(
        book_id, code, side, qty, price, key, actor, note=f"shadow:{trade_date}"
    )
    existing = paper.get_fill_for_intent(intent.intent_id)
    if existing is not None:
        return existing.fill_id
    fill = paper.execute_intent(intent.intent_id, price, actor, at=at)
    return fill.fill_id


def _buy_fees(paper: PaperAccount, qty: int, price: Decimal) -> Decimal:
    estimate = paper.estimate_fees("buy", qty, price)
    return estimate["fees"]


# ── 区间 ──
def run_shadow_range(
    db,
    book: object,
    dates: Sequence[object],
    weights_fn: object = None,
    *,
    stop_on_error: bool = False,
    actor: object = "shadow",
    prices: object = None,
    paper: PaperAccount | None = None,
    codes: Sequence[object] = (),
) -> ShadowRange:
    """逐日跑影子实盘，返回 NAV 序列（``list(result)``）。

    - ``dates``：可迭代的日期，内部归一为 ``YYYY-MM-DD`` 并**按日期升序**去重
      （保证 ``account_day.prev_nav`` 语义正确）；
    - ``weights_fn``：``callable(date) -> weights`` / 常量 ``Mapping`` / ``None``；
    - ``codes``：每日都需要取价的额外观察池（与 :func:`run_shadow_day` 的
      ``codes`` 同义，不产生成交；缺价按当日失败处理）；
    - book 必须已注册且 ``state='shadow'``：**整个区间**先校验一次
      （``book_not_shadow`` 直接抛出，不落 failed 行）；
    - 单日失败（缺价、账本错误…）记 ``status='failed'`` 后继续；
      ``stop_on_error=True`` 时记录后原样抛出；
    - ``prices`` 复用同一个行情源（``None`` 时本函数创建并关闭一个 ``RealPrices``）。
    """
    book_id = normalize_book(book)
    info = db.require_book(book_id)  # 未注册 → UnknownBookError
    if info["state"] != SHADOW_BOOK_STATE:
        raise BookNotShadowError(
            f"book {book_id} 状态为 {info['state']}，只有 shadow 簿能跑影子实盘",
            detail={"book": book_id, "state": info["state"]},
        )
    actor_text = util.require_text(actor if actor is not None else "shadow", "actor", max_len=200)
    normalized: list[str] = []
    for value in dates:
        date_text = util.to_date(value)
        if date_text not in normalized:
            normalized.append(date_text)
    normalized.sort()

    own_source = prices is None
    source = _resolve_price_source(prices)
    try:
        runs: list[ShadowRun] = []
        for date_text in normalized:
            day_weights = weights_fn(date_text) if callable(weights_fn) else weights_fn
            try:
                run = run_shadow_day(
                    db,
                    book_id,
                    date_text,
                    day_weights,
                    codes,
                    actor=actor_text,
                    prices=source,
                    paper=paper,
                )
            except (CompanyError, sqlite3.Error, OSError) as exc:
                error_text = _error_text(exc)
                LOGGER.error(
                    "shadow %s %s 失败: %s", book_id, date_text, error_text
                )
                try:
                    _record_failed(db, book_id, date_text, error_text, actor=actor_text)
                except (CompanyError, sqlite3.Error):  # pragma: no cover - DB 也坏了
                    LOGGER.exception("记录 shadow 失败日时出错: %s %s", book_id, date_text)
                if stop_on_error:
                    raise
                run = ShadowRun(
                    book=book_id,
                    trade_date=date_text,
                    status="failed",
                    error=error_text,
                    created_at=util.now_iso(),
                )
            runs.append(run)
    finally:
        if own_source and not isinstance(source, Mapping) and hasattr(source, "close"):
            source.close()

    nav_series = tuple(
        (run.trade_date, run.nav) for run in runs if run.ok and run.nav is not None
    )
    return ShadowRange(
        book=book_id,
        runs=tuple(runs),
        nav_series=nav_series,
        stop_on_error=bool(stop_on_error),
    )


def _record_failed(
    db, book_id: str, trade_date: str, error_text: str, *, actor: str = "shadow"
) -> None:
    """记一次失败（不覆盖已成功的同日记录；失败行不是账本）。"""
    now = util.now_iso()
    with db.transaction():
        db.execute(
            "INSERT INTO shadow_run(book, trade_date, status, nav_fen, ret, "
            "prices_json, fills_count, error, created_at) "
            "VALUES(?,?,'failed',NULL,NULL,'{}',0,?,?) "
            "ON CONFLICT(book, trade_date) DO NOTHING",
            (book_id, trade_date, error_text[:2000], now),
        )
        db.execute(
            "UPDATE shadow_run SET error = ?, created_at = ? "
            "WHERE book = ? AND trade_date = ? AND status = 'failed'",
            (error_text[:2000], now, book_id, trade_date),
        )
        AuditLog(db).append(
            actor,
            "shadow_day_failed",
            "shadow_run",
            f"{book_id}:{trade_date}",
            {"book": book_id, "trade_date": trade_date, "error": error_text[:2000]},
        )


# ── 读取 ──
def _row_to_run(row: Mapping[str, Any]) -> ShadowRun:
    try:
        prices_raw = json.loads(row["prices_json"] or "{}")
    except json.JSONDecodeError:  # pragma: no cover - 库内损坏时兜底
        prices_raw = {}
    prices: dict[str, Decimal] = {}
    if isinstance(prices_raw, Mapping):
        for code, value in prices_raw.items():
            try:
                prices[str(code)] = fen_to_money(to_fen(value, "price"))
            except ValidationError:  # pragma: no cover - 库内坏价格
                continue
    nav_fen = row["nav_fen"]
    ret_raw = row["ret"]
    try:
        ret_value = None if ret_raw is None else Decimal(str(ret_raw))
    except Exception:  # pragma: no cover - 库内坏比例
        ret_value = None
    return ShadowRun(
        book=row["book"],
        trade_date=row["trade_date"],
        status=row["status"],
        nav=None if nav_fen is None else fen_to_money(int(nav_fen)),
        ret=ret_value,
        prices=prices,
        fills_count=int(row["fills_count"]),
        error=row["error"] or "",
        created_at=row["created_at"],
    )


class ShadowRunner:
    """影子实盘运行器（持有默认行情源/纸面账户，便于驾驶舱与 MCP 复用）。"""

    def __init__(
        self,
        db,
        *,
        prices: object = None,
        paper: PaperAccount | None = None,
        actor: object = "shadow",
    ) -> None:
        self.db = db
        self.audit = AuditLog(db)
        self._prices = prices
        self._paper = paper
        self.actor = util.require_text(actor, "actor", max_len=200)

    # ── 运行 ──
    def run_day(
        self,
        book: object,
        trade_date: object,
        weights: Mapping[object, object] | None = None,
        codes: Sequence[object] = (),
        *,
        actor: object = None,
    ) -> ShadowRun:
        return run_shadow_day(
            self.db,
            book,
            trade_date,
            weights,
            codes,
            actor=self.actor if actor is None else actor,
            prices=self._prices,
            paper=self._paper,
        )

    def run_range(
        self,
        book: object,
        dates: Sequence[object],
        weights_fn: object = None,
        *,
        stop_on_error: bool = False,
        actor: object = None,
        codes: Sequence[object] = (),
    ) -> ShadowRange:
        return run_shadow_range(
            self.db,
            book,
            dates,
            weights_fn,
            stop_on_error=stop_on_error,
            actor=self.actor if actor is None else actor,
            prices=self._prices,
            paper=self._paper,
            codes=codes,
        )

    # ── 读 ──
    def get_run(self, book: object, trade_date: object) -> ShadowRun | None:
        book_id = normalize_book(book)
        date_text = util.to_date(trade_date)
        row = self.db.query_one(
            "SELECT * FROM shadow_run WHERE book = ? AND trade_date = ?",
            (book_id, date_text),
        )
        return None if row is None else _row_to_run(row)

    def list_runs(
        self, book: object | None = None, *, status: str | None = None, limit: int = 50
    ) -> list[ShadowRun]:
        if status is not None and status not in ("ok", "failed"):
            raise ValidationError(
                "status 必须是 ok/failed", detail={"field": "status", "status": str(status)}
            )
        if isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0:
            raise ValidationError("limit 必须是正整数", detail={"field": "limit"})
        clauses: list[str] = []
        args: list[Any] = []
        if book is not None:
            clauses.append("book = ?")
            args.append(normalize_book(book))
        if status is not None:
            clauses.append("status = ?")
            args.append(status)
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        args.append(int(limit))
        rows = self.db.query(
            f"SELECT * FROM shadow_run{where} ORDER BY trade_date DESC LIMIT ?",
            tuple(args),
        )
        return [_row_to_run(row) for row in rows]

    def nav_series(
        self, book: object, dates: Sequence[object] | None = None
    ) -> list[tuple[str, Decimal]]:
        """成功日的 NAV 序列（升序）；``dates`` 给定时只取这些日子。"""
        book_id = normalize_book(book)
        clauses = ["book = ?", "status = 'ok'", "nav_fen IS NOT NULL"]
        args: list[Any] = [book_id]
        if dates is not None:
            wanted = sorted({util.to_date(value) for value in dates})
            if not wanted:
                return []
            clauses.append(f"trade_date IN ({','.join('?' * len(wanted))})")
            args.extend(wanted)
        rows = self.db.query(
            f"SELECT trade_date, nav_fen FROM shadow_run WHERE {' AND '.join(clauses)} "
            "ORDER BY trade_date ASC",
            tuple(args),
        )
        return [
            (str(row["trade_date"]), fen_to_money(int(row["nav_fen"]))) for row in rows
        ]

    def summary(self, book: object, *, limit: int = 30) -> dict[str, Any]:
        """驾驶舱摘要：最近运行 + NAV 序列 + 成功率。"""
        book_id = normalize_book(book)
        runs = self.list_runs(book_id, limit=limit)
        series = self.nav_series(book_id)
        failed = sum(1 for run in runs if not run.ok)
        latest = runs[0] if runs else None
        return {
            "book": book_id,
            "runs": [run.to_dict() for run in runs],
            "nav_series": [
                {"trade_date": date, "nav": float(nav)} for date, nav in series
            ],
            "latest": None if latest is None else latest.to_dict(),
            "ok_count": len(runs) - failed,
            "failed_count": failed,
            "first_nav": float(series[0][1]) if series else None,
            "last_nav": float(series[-1][1]) if series else None,
        }


# ── 工具 ──
def _held_positions(db, book_id: str) -> dict[str, int]:
    rows = db.query(
        "SELECT code, qty FROM position WHERE book = ? AND qty > 0 ORDER BY code",
        (book_id,),
    )
    return {str(row["code"]): int(row["qty"]) for row in rows}


def _normalize_weights(weights: Mapping[object, object]) -> dict[str, Decimal]:
    if not isinstance(weights, Mapping):
        raise ValidationError("weights 必须是 dict[code, weight]", detail={"field": "weights"})
    out: dict[str, Decimal] = {}
    total = ZERO
    for raw_code, raw_weight in weights.items():
        code = normalize_code(raw_code)
        weight = to_decimal(raw_weight, "weight")
        if weight < 0:
            raise ValidationError(
                f"weight 不能为负: {code}", detail={"field": "weights", "code": code}
            )
        if weight > 1:
            raise ValidationError(
                f"weight 不能大于 1: {code}", detail={"field": "weights", "code": code}
            )
        if code in out:
            raise ValidationError(
                f"weights 代码重复: {code}", detail={"field": "weights", "code": code}
            )
        out[code] = weight
        total += weight
    if total > 1:
        raise ValidationError(
            f"权重合计不能大于 1（本账本不允许杠杆）: {total}",
            detail={"field": "weights", "total": format(total, "f")},
        )
    return out


def _unique_codes(codes: Iterable[object]) -> list[str]:
    seen: list[str] = []
    for value in codes:
        code = normalize_code(value)
        if code not in seen:
            seen.append(code)
    return seen


def _target_qty(target_value: Decimal, price: Decimal) -> int:
    """目标市值 → 目标股数（向下取整到手，不足一手为 0）。"""
    if price <= 0 or target_value <= 0:
        return 0
    lots = (target_value / price / Decimal(LOT)).to_integral_value(rounding=ROUND_DOWN)
    return max(int(lots), 0) * LOT


def _close_to_price(value: object) -> Decimal | None:
    """原始 close（REAL/TEXT）→ 分精度的 Decimal 元；非法/非正 → None（缺价）。"""
    if value is None:
        return None
    try:
        amount = to_decimal(value, "close")
    except ValidationError:
        return None
    if amount <= 0:
        return None
    return fen_to_money(to_fen(amount, "close"))


def _at(trade_date: str, hhmmss: str) -> str:
    """把交易日 + 收盘时刻变成本地时区 ISO（让 fill.trade_date 等于该交易日）。"""
    return util.to_iso(f"{trade_date}T{hhmmss}")


def _prices_json(prices: Mapping[str, Decimal]) -> str:
    return json.dumps(
        {code: format(price, "f") for code, price in prices.items()},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )


def _write_ok_row(
    db,
    book_id: str,
    trade_date: str,
    nav: Decimal,
    ret: Decimal,
    prices: Mapping[str, Decimal],
    fills_count: int,
    now: str,
) -> None:
    db.execute(
        "INSERT INTO shadow_run(book, trade_date, status, nav_fen, ret, prices_json, "
        "fills_count, error, created_at) VALUES(?,?,'ok',?,?,?,?,'',?) "
        "ON CONFLICT(book, trade_date) DO UPDATE SET status = 'ok', "
        "nav_fen = excluded.nav_fen, ret = excluded.ret, "
        "prices_json = excluded.prices_json, fills_count = excluded.fills_count, "
        "error = '', created_at = excluded.created_at",
        (
            book_id,
            trade_date,
            to_fen(nav, "nav"),
            format(ret, "f"),
            _prices_json(prices),
            int(fills_count),
            now,
        ),
    )


def _resolve_price_source(prices: object) -> object:
    if prices is None:
        return RealPrices()
    if isinstance(prices, Mapping):
        return prices
    if hasattr(prices, "close_prices"):
        return prices
    raise ValidationError(
        "prices 必须是 None / dict[code, price] / 带 close_prices 的对象",
        detail={"field": "prices"},
    )


def _error_text(exc: BaseException) -> str:
    """失败日的错误描述（带稳定 code，方便驾驶舱过滤）。"""
    code = getattr(exc, "code", None)
    label = type(exc).__name__ if not code else f"{type(exc).__name__}({code})"
    return f"{label}: {exc}"


__all__ = [
    "DEFAULT_KLINE_DB",
    "KLINE_ENV",
    "RealPrices",
    "ShadowRunner",
    "run_shadow_day",
    "run_shadow_range",
]
