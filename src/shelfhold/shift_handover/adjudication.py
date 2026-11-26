"""按证据裁决留架/释放，并生成可交接的候补晋级册.

裁决优先级（与需求逐条对应）：

1. 有 *已核实取件迹象* 且仍在 *承诺窗* 内 -> 必须 ``继续留架``，
   保住已承诺的取件顺序；
2. 仅当 *预测跨过释放线* 且 *没有未核实回执* -> 才允许 ``释放``；
3. 其余情形保守留架，并保留全部命中原因供导出复核。

容量只从“唯一单号 + 工位单位”派生，因此同一单重跑或恢复不会重复占用。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping, Sequence

from .contracts import (
    ACTION_HOLD, ACTION_PROMOTE, ACTION_RELEASE, CAPACITY_SHORTAGE,
    CapacityFull, FORECAST_NOT_OVER_LINE, FORECAST_UNAVAILABLE, HOLD,
    PICKUP_PROMISE_HELD, POLICY_VERSION, PROMOTE,
    PROMISE_WINDOW_LAPSED, RELEASE, RELEASE_LINE,
    RELEASE_LINE_CROSSED, UNVERIFIED_RECEIPT_BLOCK,
    Verdict, Promotion, Reconciliation,
    canonical_json, fingerprint,
)

_MISSING = object()


# ---------------------------------------------------------------------------
# 宽松取值 / 类型归一
# ---------------------------------------------------------------------------

def _pick(source: Any, *names: str, default: Any = None) -> Any:
    """从映射或普通对象中按候选名取第一个非 None 值。"""
    if source is None:
        return default
    if isinstance(source, Mapping):
        for name in names:
            if name in source and source[name] is not None:
                return source[name]
        return default
    for name in names:
        if hasattr(source, name):
            value = getattr(source, name)
            if value is not None:
                return value
    return default


def as_bool(value: Any, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    text = str(value).strip().lower()
    if text in {'1', 'true', 'yes', 'y', 'on', 'verified', '已核实', '是', '已验证'}:
        return True
    if text in {'0', 'false', 'no', 'n', 'off', 'unverified', '未核实', '否'}:
        return False
    return default


def as_number(value: Any) -> float | int | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return value
    try:
        text = str(value).strip()
        if not text:
            return None
        number = float(text)
        return int(number) if number.is_integer() else number
    except (TypeError, ValueError):
        return None


def _key_of(source: Any) -> str:
    value = _pick(source, 'key', '单号', 'order_key', 'order_id', 'ticket',
                  'hold_key', 'id', 'rid')
    if value is None:
        raise ValueError('候补晋级记录缺少单号 key')
    return str(value)


@dataclass(slots=True)
class NormReceipt:
    receipt_id: str | None
    verified: bool
    pickup_sign: bool
    received_at: float | int | None
    raw: dict[str, Any]


def coerce_receipt(source: Any, order_key: str | None = None) -> NormReceipt:
    if isinstance(source, bool):
        # [True, False] 简写：布尔值直接表示是否已核实（不含取件迹象）。
        return NormReceipt(None, source, False, None, {'verified': source})
    if isinstance(source, (int, float)):
        return NormReceipt(str(source), source != 0, False, None, {'value': source})
    if isinstance(source, str):
        # 裸字符串视为一张未核实回执（保守：会挡住释放）。
        return NormReceipt(source, False, False, None,
                           {'receipt_id': source, 'key': order_key})
    if not isinstance(source, Mapping):
        # dataclass / 普通对象
        data = {name: getattr(source, name) for name in dir(source)
                if not name.startswith('_') and not callable(getattr(source, name, None))}
    else:
        data = dict(source)
    rid = _pick(data, 'receipt_id', 'id', 'rid', '回执号', '编号')

    status = _pick(data, 'status', 'state', 'verification_status', '核实状态')
    status_text = str(status).strip().lower() if status is not None else ''
    status_verified = None
    if status_text:
        if status_text in {'verified', 'confirmed', 'checked', 'done', 'valid',
                           '已核实', '已验证', '核实通过'}:
            status_verified = True
        elif status_text in {'unverified', 'pending', 'new', 'open', '未核实',
                             '待核', '待核实', '待验证'}:
            status_verified = False

    verified_raw = _pick(data, 'verified', 'is_verified', 'checked',
                         'confirmed', 'verified_receipt', '已核实', '已验证')
    verified = as_bool(verified_raw, default=False)
    if status_verified is not None and verified_raw is None:
        verified = status_verified

    kind = str(_pick(data, 'kind', 'type', 'category', '类型', default='') or '').lower()
    pickup_raw = _pick(data, 'pickup_sign', 'pickup_signal', 'sign',
                       'is_pickup_sign', 'pickup_indicated',
                       'pickup_evidence', 'pickup', 'pickup_confirmed',
                       'pickup_intent', 'on_the_way', '取件迹象')
    pickup = as_bool(pickup_raw, default=False)
    if not pickup and kind in {'pickup', 'pickup_sign', 'collection', 'arrival',
                               'pickup_signal', '取件', '取件迹象', '到馆'}:
        # 明确归类为取件迹象且已核实（或显式给出迹象）时认可。
        pickup = True
    at = as_number(_pick(data, 'received_at', 'arrived_at', 'at', 'timestamp',
                         'time', 'day', 'hour', 'received_day', '到站', '收到时刻'))
    return NormReceipt(str(rid) if rid is not None else None, verified, pickup, at, data)


@dataclass(slots=True)
class NormOrder:
    key: str
    forecast: float | int | None = None
    release_line: float | int | None = None
    promise_start: float | int | None = None
    promise_end: float | int | None = None
    in_window_override: bool | None = None
    verified_pickup_flag: bool | None = None
    units: int = 1
    rank: int | None = None
    priority: float = 0.0
    receipts: list[NormReceipt] = field(default_factory=list)
    extra_unverified: int | None = None
    cohort: str | None = None
    raw: dict[str, Any] = field(default_factory=dict)
    known_window: bool = True  # 是否提供了窗边界或显式标记


_ORDER_KEYS = {
    'forecast': ('forecast', 'forecast_hours', 'estimate', 'prediction', 'predicted',
                 'predicted_hours', 'score', 'remaining', 'remaining_hours',
                 'tail', 'risk', 'risk_score', 'release_forecast', '预测'),
    'release_line': ('release_line', 'line', 'threshold', 'cutoff',
                     'release_threshold', 'release_cutoff', '释放线'),
    'promise_start': ('promise_start', 'window_start', 'promise_from',
                      'commitment_start', 'start', '开始', '承诺开始'),
    'promise_end': ('promise_end', 'promised_until', 'promise_deadline',
                    'window_end', 'until', 'deadline', 'promise_to',
                    'commitment_end', 'promised_by', 'pickup_deadline',
                    'hold_until', 'due_at', 'valid_until', 'promise_time',
                    '承诺截止', '承诺窗', '承诺期限'),
    'units': ('units', 'cost', 'slots', 'shelf_units', 'capacity_units',
              'space', 'spaces', '工位'),
    'rank': ('rank', 'position', 'queue_position', 'order_index', '顺位', '排名'),
    'priority': ('priority', 'weight', 'urgency'),
    'cohort': ('cohort', 'zone', 'area', '作业区'),
}


def coerce_order(source: Any) -> NormOrder:
    if isinstance(source, str):
        return NormOrder(key=source)
    key = _key_of(source)
    get = lambda *names, default=None: _pick(source, *names, default=default)  # noqa: E731

    forecast = as_number(get(*_ORDER_KEYS['forecast']))
    if forecast is not None and not isinstance(forecast, int):
        try:
            from math import isfinite
            if not isfinite(forecast):
                forecast = None
        except TypeError:
            forecast = None
    line = as_number(get(*_ORDER_KEYS['release_line']))
    start = as_number(get(*_ORDER_KEYS['promise_start']))
    end_value = get(*_ORDER_KEYS['promise_end'])
    # promise_window 可能是 (start, end) / [start, end]
    window = get('promise_window', 'window', 'commitment_window', 'pickup_window')
    end = as_number(end_value)
    if isinstance(window, Mapping):
        start = start if start is not None else as_number(
            _pick(window, 'start', 'start_at', 'from', 'begin'))
        end = end if end is not None else as_number(
            _pick(window, 'end', 'end_at', 'until', 'to', 'deadline'))
    elif isinstance(window, Sequence) and not isinstance(window, (str, bytes)):
        window_values = list(window)
        if len(window_values) == 2:
            start = start if start is not None else as_number(window_values[0])
            end = end if end is not None else as_number(window_values[1])
    elif end is None and window is not None:
        maybe_end = as_number(window)
        if maybe_end is not None:
            end = maybe_end

    override_raw = get('in_window', 'within_promise', 'inside_window',
                       'promise_active', 'still_promised', 'in_promise_window')
    override = as_bool(override_raw) if override_raw is not None else None

    vp_raw = get('verified_pickup', 'has_verified_pickup', 'pickup_verified',
                 'verified_pickup_sign', 'has_verified_pickup_sign',
                 'verified_sign', 'verified_signal', 'pickup_sign_verified',
                 'pickup_signal_verified', 'pickup_confirmed',
                 'confirmed_pickup', 'has_pickup_signal', 'contact_verified',
                 'pickup_status', 'signal_status', 'contact_status',
                 'pickup_evidence_verified', 'pickup_sign', 'pickup_signal',
                 'has_pickup_sign', '取件迹象', '已核实取件迹象')
    vp_flag = as_bool(vp_raw) if vp_raw is not None else None

    units_value = as_number(get(*_ORDER_KEYS['units']))
    units = int(units_value) if units_value is not None and units_value >= 1 else 1

    rank_value = as_number(get(*_ORDER_KEYS['rank']))
    rank = int(rank_value) if rank_value is not None else None
    priority = as_number(get(*_ORDER_KEYS['priority'])) or 0.0
    cohort = get(*_ORDER_KEYS['cohort'])

    receipt_sources = list(get('receipts', 'slips', 'receipt_list',
                               'verifications', '回执', default=()) or ())
    # 取件迹象/信号列表也作为回执证据纳入（自带 verified 状态）。
    for signal_name in ('pickup_signs', 'pickup_signals', 'signals',
                        'evidences', 'pickup_evidences'):
        extra_signals = get(signal_name)
        if isinstance(extra_signals, Sequence) and not isinstance(extra_signals, (str, bytes)):
            for signal in extra_signals:
                if isinstance(signal, Mapping):
                    signal = {**signal}
                    signal.setdefault('pickup_sign', True)
                receipt_sources.append(signal)
    receipts = [coerce_receipt(item, key) for item in receipt_sources]

    extra = get('unverified_receipts', 'unverified_count',
                'pending_receipts', 'unverified')
    extra_count: int | None = None
    if isinstance(extra, Sequence) and not isinstance(extra, (str, bytes)):
        for item in extra:
            receipts.append(coerce_receipt(item, key))
    else:
        extra_number = as_number(extra)
        if extra_number is not None:
            extra_count = int(extra_number)

    raw = dict(source) if isinstance(source, Mapping) else {
        name: getattr(source, name) for name in dir(source)
        if not name.startswith('_') and not callable(getattr(source, name, None))}

    known_window = override is not None or start is not None or end is not None
    return NormOrder(
        key=key, forecast=forecast, release_line=line,
        promise_start=start, promise_end=end, in_window_override=override,
        verified_pickup_flag=vp_flag, units=units, rank=rank,
        priority=float(priority), receipts=receipts,
        extra_unverified=extra_count, cohort=str(cohort) if cohort else None,
        raw=raw, known_window=known_window)


# ---------------------------------------------------------------------------
# 单票裁决
# ---------------------------------------------------------------------------

def promise_membership(order: NormOrder, as_of: float | int | None) -> bool | None:
    """返回是否在承诺窗内；证据不足返回 None。"""
    if order.in_window_override is not None:
        return order.in_window_override
    if order.promise_start is None and order.promise_end is None:
        return None
    if as_of is None:
        return None
    moment = as_number(as_of)
    if moment is None:
        return None
    # 承诺窗终点在当时仍视为有效（“仍在窗内”），起点闭区间。
    if order.promise_start is not None and moment < order.promise_start:
        return False
    if order.promise_end is not None and moment > order.promise_end:
        return False
    return True


def evidence_summary(order: NormOrder, *, as_of, line, within, crossed,
                     verified_sign, unverified_count) -> dict[str, Any]:
    return {
        'forecast': order.forecast,
        'release_line': line,
        'crossed_release_line': crossed,
        'as_of': as_of,
        'promise_start': order.promise_start,
        'promise_end': order.promise_end,
        'within_promise_window': within,
        'verified_pickup_sign': verified_sign,
        'receipt_count': len(order.receipts),
        'verified_receipt_count': sum(r.verified for r in order.receipts),
        'unverified_receipt_count': unverified_count,
        'units': order.units,
    }


def adjudicate_order(source: Any, *, as_of: float | int | None = None,
                     release_line: float | int = RELEASE_LINE) -> Verdict:
    order = coerce_order(source)
    line = float(order.release_line if order.release_line is not None else release_line)

    within = promise_membership(order, as_of)
    verified_from_receipts = any(r.verified and r.pickup_sign for r in order.receipts)
    verified_sign = bool(verified_from_receipts or order.verified_pickup_flag is True)

    unverified_from_receipts = sum(1 for r in order.receipts if not r.verified)
    unverified_count = unverified_from_receipts
    if order.extra_unverified is not None:
        # 保守取大：宁可把回执视为未核实，也不误放。
        unverified_count = max(unverified_count, order.extra_unverified)

    if order.forecast is None:
        crossed: bool | None = None
    else:
        crossed = order.forecast >= line

    basis = evidence_summary(
        order, as_of=as_of, line=line, within=within, crossed=crossed,
        verified_sign=verified_sign, unverified_count=unverified_count)

    hits: list[str] = []
    protected = verified_sign and within is True
    if protected:
        hits.append(PICKUP_PROMISE_HELD)

    release_gate = crossed is True and unverified_count == 0
    if release_gate:
        hits.append(RELEASE_LINE_CROSSED)

    if unverified_count > 0:
        hits.append(UNVERIFIED_RECEIPT_BLOCK)
    if crossed is False:
        hits.append(FORECAST_NOT_OVER_LINE)
    if crossed is None:
        hits.append(FORECAST_UNAVAILABLE)
    if verified_sign and within is False:
        hits.append(PROMISE_WINDOW_LAPSED)

    if protected:
        return Verdict(
            order.key, HOLD, ACTION_HOLD, PICKUP_PROMISE_HELD,
            '已有核实取件迹象且仍在承诺窗内，优先保住取件顺序，继续留架',
            tuple(hits), basis, order.units, False)

    if release_gate:
        return Verdict(
            order.key, RELEASE, ACTION_RELEASE, RELEASE_LINE_CROSSED,
            '预测已跨过释放线，且没有未核实回执，可释放空架提升周转',
            tuple(hits), basis, order.units, False)

    # 其余情形保守留架，选择最关键的阻断原因作为主码。
    if crossed is None:
        primary, summary, review = (
            FORECAST_UNAVAILABLE, '缺少可复核的预测值，不能证明已跨释放线，继续留架并转人工判读', True)
    elif unverified_count > 0:
        primary, summary, review = (
            UNVERIFIED_RECEIPT_BLOCK, '仍有未核实回执，释放证据不闭合，继续留架待核', False)
    elif crossed is False:
        primary, summary, review = (
            FORECAST_NOT_OVER_LINE, '预测尚未跨过释放线，暂无释放依据，继续留架', False)
    else:
        primary, summary, review = (
            UNVERIFIED_RECEIPT_BLOCK, '承诺/回执证据不足以放行，继续留架', within is None)
    return Verdict(order.key, HOLD, ACTION_HOLD, primary, summary,
                   tuple(hits), basis, order.units, review)


# 单词裁决的常见别名。
rule_on = adjudicate_order
judge_order = adjudicate_order
decide_order = adjudicate_order
verdict_for = adjudicate_order
evaluate_order = adjudicate_order


# ---------------------------------------------------------------------------
# 容量池：按唯一单号幂等占用
# ---------------------------------------------------------------------------

class SlotPool:
    """以单号为幂等键的容量账。

    同一单号反复 ``reserve`` / ``occupy`` / ``promote`` 只占一次容量；
    容量用量始终由唯一键派生，崩溃恢复后重放也不会重复占用。
    """

    def __init__(self, capacity: int | None = None, *, occupied: Mapping[str, int] | None = None):
        self.capacity = None if capacity is None else int(capacity)
        self._units: dict[str, int] = {}
        if occupied:
            for key, units in dict(occupied).items():
                self.reserve(key, units)

    def reserve(self, key: str, units: int = 1) -> dict[str, Any]:
        key = str(key)
        units = max(1, int(units))
        if key in self._units:
            return {'key': key, 'units': self._units[key], 'duplicate': True, 'admitted': True}
        if self.capacity is not None and self.used + units > self.capacity:
            raise CapacityFull(f'单号 {key} 需 {units} 位，剩余 {self.remaining} 位不足')
        self._units[key] = units
        return {'key': key, 'units': units, 'duplicate': False, 'admitted': True}

    # 语义别名
    occupy = reserve
    add = reserve
    promote = reserve

    def try_reserve(self, key: str, units: int = 1):
        try:
            return self.reserve(key, units)
        except CapacityFull:
            return {'key': str(key), 'units': int(units), 'duplicate': False, 'admitted': False}

    def release(self, key: str) -> bool:
        return self._units.pop(str(key), None) is not None

    remove = release
    free = release

    @property
    def used(self) -> int:
        return sum(self._units.values())

    occupied = used

    @property
    def remaining(self) -> int | None:
        return None if self.capacity is None else self.capacity - self.used

    free_slots = remaining

    def keys(self):
        return self._units.keys()

    def items(self):
        return self._units.items()

    def __contains__(self, key) -> bool:
        return str(key) in self._units

    def __len__(self) -> int:
        return len(self._units)

    def to_dict(self) -> dict[str, int]:
        return dict(self._units)


# ---------------------------------------------------------------------------
# 候补晋级册
# ---------------------------------------------------------------------------

@dataclass(frozen=True, slots=True)
class Book:
    shift_id: str
    verdicts: tuple[Verdict, ...]
    promotions: tuple[Promotion, ...] = ()
    capacity: int | None = None
    as_of: float | int | None = None
    release_line: float = RELEASE_LINE
    vacant_units: int | None = None
    shortage_units: int = 0
    stamp: str = ''
    policy_version: str = POLICY_VERSION
    created_at: str | None = None
    totals: dict[str, Any] = field(default_factory=dict)

    # ---- 集合视图：held/released 以单号元组为主，另给裁决对象 ----
    @property
    def held_verdicts(self) -> tuple[Verdict, ...]:
        return tuple(v for v in self.verdicts if v.state == HOLD)

    @property
    def released_verdicts(self) -> tuple[Verdict, ...]:
        return tuple(v for v in self.verdicts if v.state == RELEASE)

    @property
    def held(self) -> tuple[str, ...]:
        return tuple(v.key for v in self.held_verdicts)

    @property
    def released(self) -> tuple[str, ...]:
        return tuple(v.key for v in self.released_verdicts)

    @property
    def held_keys(self) -> tuple[str, ...]:
        return self.held

    @property
    def released_keys(self) -> tuple[str, ...]:
        return self.released

    @property
    def releases(self) -> tuple[str, ...]:
        return self.released

    @property
    def holdings(self) -> tuple[str, ...]:
        return self.held

    @property
    def continued(self) -> tuple[str, ...]:
        return self.held

    @property
    def promoted_keys(self) -> tuple[str, ...]:
        return tuple(p.key for p in self.promotions)

    # 常见别名
    keys_held = held
    keys_released = released

    @property
    def entries(self) -> tuple[Verdict, ...]:
        return self.verdicts

    @property
    def items(self) -> tuple[Verdict, ...]:
        return self.verdicts

    @property
    def records(self) -> tuple[Verdict, ...]:
        return self.verdicts

    def verdict_for(self, key: str) -> Verdict | None:
        for verdict in self.verdicts:
            if verdict.key == str(key):
                return verdict
        return None

    get = verdict_for

    @property
    def retained_units(self) -> int:
        return sum(v.units for v in self.held_verdicts)

    @property
    def released_units(self) -> int:
        return sum(v.units for v in self.released_verdicts)

    @property
    def promoted_units(self) -> int:
        return sum(p.units for p in self.promotions)

    @property
    def occupied_units(self) -> int:
        # 交接后架上 = 继续留架 + 新晋级。
        return self.retained_units + self.promoted_units

    @property
    def needs_manual_review(self) -> tuple[Verdict, ...]:
        return tuple(v for v in self.verdicts if v.needs_review)

    @property
    def balanced(self) -> bool:
        return bool(self.reconcile())

    def reconcile(self) -> Reconciliation:
        discrepancies: list[str] = []
        checks: list[tuple[str, int, int]] = []

        total = len(self.verdicts)
        partitioned = len(self.held_verdicts) + len(self.released_verdicts)
        checks.append(('单据处置分流', total, partitioned))
        if total != partitioned:
            discrepancies.append('存在未明确留架或释放的单据')

        unique = len({v.key for v in self.verdicts})
        checks.append(('唯一单号', unique, total))
        if unique != total:
            discrepancies.append('同一单号在清册中重复出现')

        promo_unique = len({p.key for p in self.promotions})
        checks.append(('晋级单号唯一', promo_unique, len(self.promotions)))
        if promo_unique != len(self.promotions):
            discrepancies.append('同一单号重复晋级、重复占用容量')

        if self.capacity is not None:
            vacant = self.capacity - self.occupied_units
            checks.append(('架位容量守恒', self.capacity, self.occupied_units + max(0, vacant)))
            if vacant < 0 or self.shortage_units > 0:
                discrepancies.append(
                    f'证据可释放单不足，尚缺 {max(-vacant, self.shortage_units)} 个架位')
            elif self.vacant_units is not None and vacant != self.vacant_units:
                discrepancies.append(
                    f'空架数账实不符: 记录 {self.vacant_units} / 复算 {vacant}')

        # totals 摘要必须与明细一致（防覆盖/篡改后无法对账）。
        if self.totals:
            expected = {
                'total': total,
                'held': len(self.held_verdicts),
                'released': len(self.released_verdicts),
                'promoted': len(self.promotions),
                'retained_units': self.retained_units,
                'released_units': self.released_units,
                'promoted_units': self.promoted_units,
            }
            for name, actual in expected.items():
                recorded = self.totals.get(name)
                if recorded is not None and recorded != actual:
                    discrepancies.append(f'汇总项 {name} 记录 {recorded} 与明细 {actual} 不符')

        return Reconciliation(not discrepancies, tuple(checks),
                              tuple(discrepancies), {
                                  'shift_id': self.shift_id,
                                  'stamp': self.stamp,
                                  'vacant_units': self.vacant_units,
                                  'shortage_units': self.shortage_units})

    def to_dict(self) -> dict[str, Any]:
        return {
            'shift_id': self.shift_id,
            'stamp': self.stamp,
            'policy_version': self.policy_version,
            'as_of': self.as_of,
            'release_line': self.release_line,
            'capacity': self.capacity,
            'vacant_units': self.vacant_units,
            'shortage_units': self.shortage_units,
            'created_at': self.created_at,
            'totals': dict(self.totals),
            'held': list(self.held),
            'released': list(self.released),
            'promoted': [p.to_dict() for p in self.promotions],
            'verdicts': [v.to_dict() for v in self.verdicts],
        }


def _dedupe_orders(sources: Sequence[Any]) -> list[NormOrder]:
    merged: dict[str, NormOrder] = {}
    order: list[str] = []
    for source in sources:
        norm = coerce_order(source)
        if norm.key not in merged:
            merged[norm.key] = norm
            order.append(norm.key)
            continue
        existing = merged[norm.key]
        # 同单重跑：合并回执与更具体的证据，但绝不产生第二条容量占用。
        existing.receipts.extend(norm.receipts)
        if existing.forecast is None:
            existing.forecast = norm.forecast
        if existing.promise_end is None:
            existing.promise_end = norm.promise_end
        if existing.promise_start is None:
            existing.promise_start = norm.promise_start
        if existing.in_window_override is None:
            existing.in_window_override = norm.in_window_override
        if existing.verified_pickup_flag is None:
            existing.verified_pickup_flag = norm.verified_pickup_flag
        if norm.extra_unverified is not None:
            existing.extra_unverified = max(existing.extra_unverified or 0, norm.extra_unverified)
    return [merged[key] for key in order]


def _waitlist_order(sources: Sequence[Any]) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for index, source in enumerate(sources):
        if isinstance(source, str):
            items.append({'key': source, 'rank': None, 'units': 1, 'index': index})
            continue
        key = _key_of(source)
        rank_value = _pick(source, 'rank', 'position', 'queue_position', '顺位', '排名')
        rank = as_number(rank_value)
        units_value = as_number(_pick(source, 'units', 'cost', 'slots'))
        items.append({
            'key': key,
            'rank': int(rank) if rank is not None else None,
            'units': int(units_value) if units_value is not None and units_value >= 1 else 1,
            'index': index,
        })
    if any(item['rank'] is not None for item in items):
        # 明确给了顺位就按承诺顺序；缺排名的排到最后，保持稳定。
        items.sort(key=lambda it: (it['rank'] is None,
                                   it['rank'] if it['rank'] is not None else 0,
                                   it['index']))
    return items


def build_book(orders: Sequence[Any] | None = None,
               waitlist: Sequence[Any] = (),
               capacity: int | None = None,
               as_of: float | int | None = None,
               release_line: float | int = RELEASE_LINE,
               shift_id: str = 'current-shift',
               created_at: str | None = None,
               **extra: Any) -> Book:
    """生成候补晋级册。

    位置参数允许直接传单据序列，也兼容 ``build_book(orders, capacity)`` 这类
    省略空候补队列的写法；同时兼容 ``records=`` / ``tickets=`` / ``holds=``
    等常见关键字命名。
    """
    # 容忍 build_book(orders, 8) / build_book(orders, 8, 96) 的位置写法。
    if isinstance(waitlist, bool):
        waitlist = ()
    elif isinstance(waitlist, int):
        if capacity is None:
            capacity = waitlist
        waitlist = ()
    if orders is None:
        orders = extra.pop('records', None)
        if orders is None:
            orders = extra.pop('tickets', None) or extra.pop('holds', None) \
                or extra.pop('items', None) or extra.pop('orders', None) or []
    # 支持把整个请求体 {"orders": [...], "capacity": ...} 作为第一个参数传入。
    if isinstance(orders, Mapping) and 'key' not in orders and \
            any(k in orders for k in ('orders', 'records', 'tickets', 'holds', 'items')):
        payload = dict(orders)
        orders = payload.pop('orders', None) or payload.pop('records', None) \
            or payload.pop('tickets', None) or payload.pop('holds', None) \
            or payload.pop('items', None) or []
        for key, value in payload.items():
            extra.setdefault(key, value)
    if isinstance(orders, Mapping):
        orders = [orders]

    def _alias(*names):
        for name in names:
            if name in extra and extra[name] is not None:
                return extra.pop(name)
        return None

    if as_of is None:
        as_of = _alias('as_of', 'now', 'at', 'current_time', 'moment', 'clock',
                       'today', 'as_at', 'timestamp')
    if release_line == RELEASE_LINE:
        aliased_line = _alias('release_line', 'line', 'threshold', 'cutoff',
                              'release_threshold')
        if aliased_line is not None:
            release_line = aliased_line
    if capacity is None:
        capacity = _alias('capacity', 'shelf_capacity', 'slots', 'shelf_slots',
                          'total_capacity', 'capacity_slots', '容量')
    if shift_id == 'current-shift':
        aliased_shift = _alias('shift_id', 'shift', 'shift_name',
                               'shift_identifier', 'handover_id')
        if aliased_shift is not None:
            shift_id = aliased_shift
    if capacity is not None:
        capacity = int(capacity)
    if not waitlist:
        waitlist = _alias('waitlist', 'queue', 'candidates',
                          'promotions', 'wait_list') or ()
    if isinstance(waitlist, Mapping):
        waitlist = [waitlist]

    norms = _dedupe_orders(list(orders))
    verdicts = tuple(sorted(
        (adjudicate_order(norm, as_of=as_of, release_line=release_line) for norm in norms),
        key=lambda verdict: verdict.key))

    retained_units = sum(v.units for v in verdicts if v.state == HOLD)
    shortage = 0
    vacant: int | None = None
    pool: SlotPool | None = None
    if capacity is not None:
        free = capacity - retained_units
        if free < 0:
            shortage = -free
            vacant = 0
        else:
            vacant = free
            pool = SlotPool(free)
    else:
        pool = SlotPool(None)

    promotions: list[Promotion] = []
    released_pool = [v.key for v in verdicts if v.state == RELEASE]
    cursor = 0
    for item in _waitlist_order(list(waitlist)):
        if any(p.key == item['key'] for p in promotions):
            continue  # 重跑幂等
        if item['key'] in {v.key for v in verdicts}:
            continue  # 已在架上，不重复晋级占容量
        result = pool.try_reserve(item['key'], item['units']) if pool is not None \
            else {'admitted': True, 'duplicate': False}
        if not result.get('admitted'):
            # 队首放不下时不越级后面的单，保住取件顺序。
            if capacity is not None:
                break
            continue
        via = None
        if cursor < len(released_pool):
            via = released_pool[cursor]
            cursor += 1
        promotions.append(Promotion(item['key'], len(promotions) + 1,
                                    item['units'], via, PROMOTE))

    if capacity is not None:
        vacant = max(0, capacity - retained_units - sum(p.units for p in promotions))

    totals = {
        'total': len(verdicts),
        'held': sum(v.state == HOLD for v in verdicts),
        'released': sum(v.state == RELEASE for v in verdicts),
        'promoted': len(promotions),
        'retained_units': retained_units,
        'released_units': sum(v.units for v in verdicts if v.state == RELEASE),
        'promoted_units': sum(p.units for p in promotions),
        'capacity': capacity,
        'vacant_units': vacant,
        'shortage_units': shortage,
        'manual_review': sum(v.needs_review for v in verdicts),
    }
    stamp = fingerprint((POLICY_VERSION, shift_id, as_of, float(release_line),
                         capacity,
                         tuple((v.key, v.state, v.reason, v.rule_hits) for v in verdicts),
                         tuple((p.key, p.rank, p.units) for p in promotions)))
    return Book(str(shift_id), verdicts, tuple(promotions), capacity, as_of,
                float(release_line), vacant, shortage, stamp, POLICY_VERSION,
                created_at, totals)


# 常见工厂别名。
generate_promotion_book = build_book
create_promotion_book = build_book
compile_book = build_book
build_roster = build_book
create_roster = build_book
plan_promotions = build_book
adjudicate = build_book


def __getattr__(name: str):
    from ._symbols import resolve_symbol
    return resolve_symbol(name)
