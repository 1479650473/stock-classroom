# -*- coding: utf-8 -*-
"""公司后端的错误类型（纯标准库）。

设计约定：

- 每个异常都带稳定的 ``code`` 字符串，供 MCP / API / DSH Source 判定，
  不要把中文 ``message`` 当条件分支；
- ``detail`` 只放结构化上下文（id、字段名、金额分），不放原始备注等长文本；
- 业务异常一律继承 :class:`CompanyError`，上层可以统一转成
  ``{"ok": false, "code": ..., "message": ...}``。
"""
from __future__ import annotations

from typing import Any


class CompanyError(Exception):
    """公司后端所有业务错误的基类。"""

    code = "company_error"

    def __init__(self, message: str, *, detail: dict[str, Any] | None = None):
        super().__init__(str(message))
        self.message = str(message)
        self.detail: dict[str, Any] = dict(detail or {})

    def as_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"code": self.code, "message": self.message}
        if self.detail:
            payload["detail"] = self.detail
        return payload

    def __repr__(self) -> str:  # pragma: no cover - 调试用
        return f"{type(self).__name__}(code={self.code!r}, message={self.message!r})"


class ValidationError(CompanyError):
    """入参不合法（side/qty/price/日期格式等）。"""

    code = "invalid_argument"


class UnknownBookError(CompanyError):
    """book 未在 book registry 注册。"""

    code = "book_not_registered"


class BookNotPaperError(CompanyError):
    """book 不是纸面簿：研究簿只能研究，不能产生订单意向。"""

    code = "book_not_paper"


class AccountNotFoundError(CompanyError):
    """book 已注册但还没有纸面账户。"""

    code = "account_not_found"


class UnknownIntentError(CompanyError):
    """订单意向不存在。"""

    code = "intent_not_found"


class IntentNotPendingError(CompanyError):
    """订单意向不在 pending 状态，不能再次成交（含重复执行）。"""

    code = "intent_not_pending"


class InsufficientCashError(CompanyError):
    """买入所需现金（含费用与滑点）不足。"""

    code = "insufficient_cash"


class InsufficientPositionError(CompanyError):
    """卖出数量超过持仓。"""

    code = "insufficient_position"


class MissingPriceError(CompanyError):
    """日终重估缺少某些持仓的收盘价。"""

    code = "missing_price"


class EvidenceIncompleteError(CompanyError):
    """证据缺少 run_id / manifest_hash / protocol_version 等必需字段。"""

    code = "evidence_incomplete"


class EvidenceConflictError(CompanyError):
    """同一假设已有未撤回的证据；必须“先撤后改”。"""

    code = "evidence_conflict"


class UnknownEvidenceError(CompanyError):
    """证据（假设）不存在。"""

    code = "evidence_not_found"


class RiskLimitError(CompanyError):
    """限额配置不合法。"""

    code = "invalid_risk_limits"


class InboxError(CompanyError):
    """inbox 读写失败。"""

    code = "inbox_error"


class InboxWriteError(InboxError):
    """inbox 追加失败（seq 已分配，见 README 的“空洞”说明）。"""

    code = "inbox_write_failed"


class SchemaVersionError(CompanyError):
    """company.db schema 版本不匹配（不是可识别的历史版本）。"""

    code = "schema_version_mismatch"


# ── Q4: live 订单意向（人审状态机）──
class BookNotLiveError(CompanyError):
    """book 已注册但不是 live 状态，不能提交实盘订单意向。"""

    code = "book_not_live"


class UnknownLiveIntentError(CompanyError):
    """live 订单意向不存在。"""

    code = "live_intent_not_found"


class LiveIntentNotPendingError(CompanyError):
    """live 订单意向不在 pending，不能再次批准/驳回/过期。"""

    code = "live_intent_not_pending"


class LiveIntentNotApprovedError(CompanyError):
    """live 订单意向尚未被人类批准，不能记录执行。"""

    code = "live_intent_not_approved"


class LiveIntentAlreadyExecutedError(CompanyError):
    """live 订单意向已记录过执行，且订单号不同（不允许改写历史）。"""

    code = "live_intent_already_executed"


class HumanRequiredError(CompanyError):
    """该动作只能由人类（actor_kind='human'）发起，system 一律拒绝。"""

    code = "human_required"


class ConfirmationRequiredError(CompanyError):
    """缺少显式确认（``confirmed is True``）。"""

    code = "confirmation_required"


class CommitteeNotApprovedError(CompanyError):
    """引用的投委会决策不存在 / 未决 / 不是 approve。"""

    code = "committee_not_approved"


# ── Q4: 投委会 ──
class UnknownCommitteeError(CompanyError):
    """投委会决策不存在。"""

    code = "committee_not_found"


class CommitteeClosedError(CompanyError):
    """投委会决策已 finalize，不能再投票。"""

    code = "committee_not_open"


class NotCommitteeMemberError(CompanyError):
    """投票人不在该决策的成员名单里。"""

    code = "not_committee_member"


class DuplicateVoteError(CompanyError):
    """同一成员重复投票（票不可修改）。"""

    code = "duplicate_vote"


# ── Q4: 影子实盘 ──
class BookNotShadowError(CompanyError):
    """book 不是 shadow 状态，不能跑影子实盘。"""

    code = "book_not_shadow"


class PriceSourceError(CompanyError):
    """行情源不可用（库不存在 / 非只读打开失败 / URI 被拒）。"""

    code = "price_source_unavailable"


__all__ = [
    "AccountNotFoundError",
    "BookNotLiveError",
    "BookNotPaperError",
    "BookNotShadowError",
    "CommitteeClosedError",
    "CommitteeNotApprovedError",
    "CompanyError",
    "ConfirmationRequiredError",
    "DuplicateVoteError",
    "EvidenceConflictError",
    "EvidenceIncompleteError",
    "HumanRequiredError",
    "InboxError",
    "InboxWriteError",
    "InsufficientCashError",
    "InsufficientPositionError",
    "IntentNotPendingError",
    "LiveIntentAlreadyExecutedError",
    "LiveIntentNotApprovedError",
    "LiveIntentNotPendingError",
    "MissingPriceError",
    "NotCommitteeMemberError",
    "PriceSourceError",
    "RiskLimitError",
    "SchemaVersionError",
    "UnknownBookError",
    "UnknownCommitteeError",
    "UnknownEvidenceError",
    "UnknownIntentError",
    "UnknownLiveIntentError",
    "ValidationError",
]
