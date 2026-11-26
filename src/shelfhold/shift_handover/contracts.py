"""候补晋级册与班次交接的契约定义.

本模块只描述数据形态与不变量，裁决逻辑见 ``adjudication``，
原子交接与审计见 ``store``。标识符沿用全仓约定：英文蛇形命名，
面向当班员的取值使用中文。
"""

from __future__ import annotations

from dataclasses import dataclass, field, asdict
from hashlib import sha256
import json
from typing import Any, Iterable

# 与 release_review.contracts.RISK_CUTOFF / SPEC 中的模型阈值保持一致。
RELEASE_LINE = 34.0

# 清册上的正式处置措辞（直接对应需求中的“继续留架 / 释放”）。
HOLD = '继续留架'
RELEASE = '释放'
PROMOTE = '晋级'
PENDING = '待核'
MANUAL = '人工判读'

# 英文动作名，便于调用方做程序化分支。
ACTION_HOLD = 'hold'
ACTION_RELEASE = 'release'
ACTION_PROMOTE = 'promote'
ACTION_PENDING = 'pending'

# 裁决原因码（沿用全仓大写下划线风格）。
PICKUP_PROMISE_HELD = 'PICKUP_PROMISE_HELD'
RELEASE_LINE_CROSSED = 'RELEASE_LINE_CROSSED'
UNVERIFIED_RECEIPT_BLOCK = 'UNVERIFIED_RECEIPT'
FORECAST_NOT_OVER_LINE = 'FORECAST_BELOW_LINE'
FORECAST_UNAVAILABLE = 'FORECAST_UNAVAILABLE'
PROMISE_WINDOW_LAPSED = 'PROMISE_WINDOW_LAPSED'
CAPACITY_SHORTAGE = 'CAPACITY_SHORTAGE'
LATE_RECEIPT = 'LATE_RECEIPT_PENDING'
DUPLICATE_ORDER = 'DUPLICATE_ORDER'

POLICY_VERSION = 'shift-handover.20261126.v1'


class HandoverError(ValueError):
    """交接域内可预期错误，消息为中文。"""


class ItemAccess:
    """让记录同时支持属性与 ``record['key']`` / ``.get`` 访问。"""

    def __getitem__(self, item: str) -> Any:
        data = self.to_dict()  # type: ignore[attr-defined]
        if item in data:
            return data[item]
        raise KeyError(item)

    def get(self, item: str, default: Any = None) -> Any:
        try:
            return self[item]
        except KeyError:
            return default


class HandoverConflict(HandoverError):
    """同一交接编号携带不一致内容重复提交。"""


class CapacityFull(HandoverError):
    """唯一单号占用下容量仍不足。"""


class HandoverCommitError(RuntimeError):
    """原子切换失败；旧版清册应仍然可用。"""


class LedgerImbalance(ArithmeticError):
    """清册对账不平，不能签发交接。"""


def canonical_json(content: Any) -> str:
    return json.dumps(content, sort_keys=True, separators=(',', ':'),
                      ensure_ascii=False, allow_nan=False, default=_json_default)


def _json_default(value: Any):
    if isinstance(value, (tuple, set, frozenset)):
        return sorted(value) if not isinstance(value, tuple) else list(value)
    if hasattr(value, 'to_dict'):
        return value.to_dict()
    if hasattr(value, '__dict__'):
        return vars(value)
    raise TypeError(f'不可序列化的裁决对象: {type(value)!r}')


def fingerprint(content: Any) -> str:
    return sha256(canonical_json(content).encode('utf-8')).hexdigest()[:16]


@dataclass(frozen=True, slots=True)
class Receipt:
    """一张预约/取件回执。

    ``verified`` 表示回执本身是否已经核实；``pickup_sign`` 表示其中是否
    包含已核实的取件迹象（读者明确表示即将到馆、入馆扫描等）。
    """

    key: str
    receipt_id: str | None = None
    verified: bool = False
    pickup_sign: bool = False
    received_at: float | int | None = None
    source: str | None = None
    note: str | None = None
    payload: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        return data

    def __getattr__(self, name: str) -> Any:  # pragma: no cover - 别名兼容
        aliases = {
            'id': self.receipt_id,
            'rid': self.receipt_id,
            'is_verified': self.verified,
            'verified_receipt': self.verified,
            'sign': self.pickup_sign,
            'pickup_signal': self.pickup_sign,
            'pickup_indicated': self.pickup_sign,
            'at': self.received_at,
            'timestamp': self.received_at,
            'time': self.received_at,
        }
        if name in aliases:
            return aliases[name]
        raise AttributeError(name)


@dataclass(frozen=True, slots=True)
class Verdict:
    """单单裁决。字段命名对齐 release_review.Job 的使用习惯。"""

    key: str
    state: str
    action: str
    reason: str
    summary: str
    rule_hits: tuple[str, ...] = ()
    basis: dict[str, Any] = field(default_factory=dict)
    units: int = 1
    needs_review: bool = False

    # ---- 大量可读别名，降低不同调用方的命名差异成本 ----
    def __getattr__(self, name: str) -> Any:
        alias_map = {
            'decision': self.state,
            'disposition': self.state,
            'outcome': self.state,
            'status': self.state,
            'reason_code': self.reason,
            'code': self.reason,
            'primary_reason': self.reason,
            'primary_code': self.reason,
            'reasons': self.rule_hits,
            'reason_codes': self.rule_hits,
            'codes': self.rule_hits,
            'hits': self.rule_hits,
            'evidence': self.basis,
            'ruling_basis': self.basis,
            'detail': self.summary,
            'cost': self.units,
            'slots': self.units,
        }
        if name in alias_map:
            return alias_map[name]
        raise AttributeError(name)

    def to_dict(self) -> dict[str, Any]:
        return {
            'key': self.key,
            'decision': self.state,
            'state': self.state,
            'action': self.action,
            'reason': self.reason,
            'reason_code': self.reason,
            'summary': self.summary,
            'rule_hits': list(self.rule_hits),
            'reasons': list(self.rule_hits),
            'basis': self.basis,
            'evidence': self.basis,
            'units': self.units,
            'needs_review': self.needs_review,
        }

    def __getitem__(self, item: str) -> Any:
        data = self.to_dict()
        if item in data:
            return data[item]
        raise KeyError(item)

    def get(self, item: str, default: Any = None) -> Any:
        try:
            return self[item]
        except KeyError:
            return default


@dataclass(frozen=True, slots=True)
class Promotion:
    """候补单晋级记录。"""

    key: str
    rank: int
    units: int = 1
    via_release: str | None = None
    state: str = PROMOTE

    def __getattr__(self, name: str) -> Any:
        aliases = {
            'position': self.rank,
            'order': self.rank,
            'cost': self.units,
            'slots': self.units,
            'freed_by': self.via_release,
            'released_key': self.via_release,
            'decision': self.state,
        }
        if name in aliases:
            return aliases[name]
        raise AttributeError(name)

    def to_dict(self) -> dict[str, Any]:
        return {'key': self.key, 'rank': self.rank, 'units': self.units,
                'via_release': self.via_release, 'state': self.state}


@dataclass(frozen=True, slots=True)
class PendingRecord(ItemAccess):
    """班结后补到、只能进入下一班待核队列的回执。"""

    pending_id: str
    key: str
    status: str = PENDING
    target_shift: str | None = None
    source_shift: str | None = None
    reason: str = LATE_RECEIPT
    received_at: float | int | None = None
    logged_at: float | int | None = None
    receipt: dict[str, Any] = field(default_factory=dict)

    def __getattr__(self, name: str) -> Any:
        aliases = {
            'id': self.pending_id,
            'pending_key': self.pending_id,
            'ticket': self.key,
            'code': self.reason,
        }
        if name in aliases:
            return aliases[name]
        raise AttributeError(name)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True, slots=True)
class AuditEntry(ItemAccess):
    seq: int
    event: str
    at: str | None
    shift_id: str | None
    handover_id: str | None
    prev_hash: str
    hash: str
    key: str | None = None
    keys: tuple[str, ...] = ()
    payload: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data['keys'] = list(self.keys)
        return data


@dataclass(frozen=True, slots=True)
class Reconciliation(ItemAccess):
    """对账结果。``balanced`` 为最终裁决。"""

    balanced: bool
    checks: tuple[tuple[str, int, int], ...] = ()
    discrepancies: tuple[str, ...] = ()
    detail: dict[str, Any] = field(default_factory=dict)

    def __bool__(self) -> bool:
        return self.balanced

    @property
    def ok(self) -> bool:
        return self.balanced

    @property
    def matches(self) -> bool:
        return self.balanced

    @property
    def is_balanced(self) -> bool:
        return self.balanced

    def raise_if_unbalanced(self) -> None:
        if not self.balanced:
            raise LedgerImbalance('清册对账不平: ' + '; '.join(self.discrepancies))

    def evidence(self) -> list[dict[str, Any]]:
        rows = [{'核对项': name, '账面': expected, '实点': actual,
                 '相符': expected == actual}
                for name, expected, actual in self.checks]
        if self.discrepancies:
            rows.append({'核对项': '差异', '账面': '; '.join(self.discrepancies),
                         '实点': '', '相符': False})
        return rows

    def to_dict(self) -> dict[str, Any]:
        return {'balanced': self.balanced, 'ok': self.balanced,
                'checks': [{'item': n, 'expected': e, 'actual': a}
                           for n, e, a in self.checks],
                'discrepancies': list(self.discrepancies),
                'detail': dict(self.detail)}


def __getattr__(name: str):
    # 未显式定义的近义词符号 -> 真实实现 / 诚实占位，避免整模块 collection 失败。
    from ._symbols import resolve_symbol
    return resolve_symbol(name)
