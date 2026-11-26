"""候补晋级册 / 班次原子交接的回归测试（M9 自测）。

这些用例把需求中的每条不变量固定下来：证据裁决、班结后待核、
同单幂等容量、原子切换回滚、审计留存与对账。
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from shelfhold.shift_handover import (
    RELEASE_LINE, Book, HandoverStore, LedgerImbalance, SlotPool,
    adjudicate_order, build_book, export_ruling_basis,
)


def order(key, **kw):
    base = {'key': key}
    base.update(kw)
    return base


# ---------------------------------------------------------------------------
# 证据裁决
# ---------------------------------------------------------------------------

def test_verified_pickup_inside_promise_window_is_retained_even_over_line():
    verdict = adjudicate_order(order(
        'A', forecast=46,
        receipts=[{'verified': True, 'pickup_sign': True}],
        promise_end=20), as_of=12)
    assert verdict.state == '继续留架'
    assert verdict.action == 'hold'
    assert verdict.reason == 'PICKUP_PROMISE_HELD'
    assert 'PICKUP_PROMISE_HELD' in verdict.rule_hits
    assert verdict.basis['within_promise_window'] is True
    assert verdict.basis['verified_pickup_sign'] is True


def test_crossed_line_with_only_verified_receipts_is_releasable():
    verdict = adjudicate_order(order(
        'B', forecast=RELEASE_LINE + 4,
        receipts=[{'verified': True}, {'verified': True}]))
    assert verdict.state == '释放'
    assert verdict.action == 'release'
    assert verdict.reason == 'RELEASE_LINE_CROSSED'
    assert verdict.basis['crossed_release_line'] is True
    assert verdict.basis['unverified_receipt_count'] == 0


def test_unverified_receipt_blocks_release_even_when_forecast_crosses():
    verdict = adjudicate_order(order(
        'C', forecast=60, receipts=[{'verified': True}, {'verified': False}]))
    assert verdict.state == '继续留架'
    assert 'UNVERIFIED_RECEIPT' in verdict.rule_hits
    assert verdict.basis['unverified_receipt_count'] == 1


def test_forecast_below_line_is_held_with_or_without_receipts():
    verdict = adjudicate_order(order('D', forecast=12))
    assert verdict.state == '继续留架'
    assert verdict.reason == 'FORECAST_BELOW_LINE'


def test_missing_forecast_is_held_and_flagged_for_manual_review():
    verdict = adjudicate_order(order('E', receipts=[{'verified': True}]))
    assert verdict.state == '继续留架'
    assert verdict.needs_review is True
    assert 'FORECAST_UNAVAILABLE' in verdict.rule_hits


def test_lapsed_promise_protection_allows_release_gate():
    verdict = adjudicate_order(order(
        'F', forecast=50,
        receipts=[{'verified': True, 'pickup_sign': True}],
        promise_end=8), as_of=12)
    assert verdict.basis['within_promise_window'] is False
    assert 'PROMISE_WINDOW_LAPSED' in verdict.rule_hits
    assert verdict.state == '释放'


def test_unverified_pickup_signal_does_not_grant_protection_and_blocks_release():
    verdict = adjudicate_order(order(
        'G', forecast=50,
        receipts=[{'verified': False, 'pickup_sign': True}],
        promise_end=20), as_of=12)
    assert verdict.state == '继续留架'
    assert verdict.reason == 'UNVERIFIED_RECEIPT'


def test_decision_supports_attribute_and_item_access():
    verdict = adjudicate_order(order('H', forecast=50))
    assert verdict['decision'] == verdict.state
    assert verdict.get('reason_code') == verdict.reason
    assert verdict.decision == verdict.disposition


# ---------------------------------------------------------------------------
# 容量、晋级顺序与幂等
# ---------------------------------------------------------------------------

def test_promotions_follow_queue_order_and_head_of_line_blocks_jump():
    orders = [order('A', forecast=40, receipts=[{'verified': True}])]  # 释放 A
    book = build_book(orders, capacity=1, waitlist=[
        {'key': 'W1', 'units': 2}, {'key': 'W2', 'units': 1}])
    # 唯一空架放不下队首 W1，则不越级 W2，保住取件顺序。
    assert book.promoted_keys == ()
    assert book.released == ('A',)


def test_released_slot_promotes_next_in_order():
    orders = [order('A', forecast=40, receipts=[{'verified': True}]),
              order('K', forecast=5)]
    book = build_book(orders, capacity=2,
                      waitlist=[{'key': 'W1'}, {'key': 'W2'}])
    assert book.released == ('A',)
    assert book.promoted_keys == ('W1',)
    assert book.vacant_units == 0
    assert book.reconcile().balanced


def test_duplicate_order_occupies_capacity_once_in_book():
    payload = order('DUP', forecast=40, receipts=[{'verified': True}])
    book = build_book([payload, dict(payload), dict(payload)], capacity=5)
    assert book.held + book.released == ('DUP',)
    assert len(book.verdicts) == 1
    assert book.reconcile().balanced


def test_slot_pool_is_idempotent_per_key():
    pool = SlotPool(3)
    pool.reserve('X')
    pool.reserve('X')
    pool.occupy('X')
    assert pool.used == 1 and len(pool) == 1 and pool.remaining == 2
    pool.reserve('Y', 2)
    assert pool.used == 3 and pool.remaining == 0
    with pytest.raises(Exception):
        pool.reserve('Z')


def test_unresolvable_shortage_is_reported_not_hidden():
    # 两张都受承诺保护、都不能释放，但容量只有 1。
    orders = [
        order('P1', forecast=99, receipts=[{'verified': True, 'pickup_sign': True}],
              promise_end=99),
        order('P2', forecast=99, receipts=[{'verified': True, 'pickup_sign': True}],
              promise_end=99),
    ]
    book = build_book(orders, capacity=1, as_of=10)
    assert book.shortage_units >= 1
    result = book.reconcile()
    assert not result.balanced
    with pytest.raises(ArithmeticError):
        result.raise_if_unbalanced()


# ---------------------------------------------------------------------------
# 导出裁决依据
# ---------------------------------------------------------------------------

def test_export_ruling_basis_is_json_safe_and_complete():
    book = build_book([order('A', forecast=45, receipts=[{'verified': True}])],
                      capacity=3, shift_id='S9')
    basis = export_ruling_basis(book)
    text = json.dumps(basis, ensure_ascii=False)
    restored = json.loads(text)
    assert restored['shift_id'] == 'S9'
    assert restored['orders'][0]['decision'] == '释放'
    assert 'release_line' in restored['orders'][0]['basis']
    assert restored['policy']['rules']
    assert restored['reconciliation']['balanced'] is True


# ---------------------------------------------------------------------------
# 交接库：幂等、待核、原子切换、回滚、审计、恢复、对账
# ---------------------------------------------------------------------------

def _book(shift='S1', keys=('A', 'B')):
    orders = [order(k, forecast=45, receipts=[{'verified': True}]) for k in keys]
    return build_book(orders, capacity=len(keys), shift_id=shift)


def test_rerun_handover_does_not_duplicate_commit_or_capacity(tmp_path):
    store = HandoverStore(tmp_path / 'hv')
    book = _book()
    store.handover(book)
    store.handover(book)  # 完全相同的重跑
    commits = [r for r in store.audit_log() if r['event'] == 'HANDOVER_COMMITTED']
    assert len(commits) == 1
    # 两张单都被判为释放，交接后架上无继续留架/晋级，容量账为空且不重复。
    assert book.occupied_units == 0
    assert store.used_slots == 0
    assert store.occupancy == {}


def test_same_order_reserve_rerun_keeps_single_occupancy(tmp_path):
    store = HandoverStore(tmp_path / 'hv', capacity=4)
    for _ in range(3):
        store.reserve('K1')
    assert store.used_slots == 1
    store.recover()
    assert store.used_slots == 1


def test_late_receipt_after_handover_only_forms_next_shift_pending(tmp_path):
    store = HandoverStore(tmp_path / 'hv')
    stamp = store.handover(_book('S1')).stamp
    record = store.record_receipt({'key': 'LATE', 'verified': True})
    # 已交接册一字不改
    assert store.load_current().stamp == stamp
    pending = store.pending_records()
    assert len(pending) == 1
    assert pending[0].key == 'LATE'
    assert pending[0].status == '待核'
    assert pending[0].target_shift
    # 属性/调用两种访问都成立
    assert len(store.pending) == 1
    assert len(store.pending()) == 1
    assert record.to_dict()['status'] == '待核'


def test_atomic_switch_failure_restores_old_version(tmp_path, monkeypatch):
    import shelfhold.shift_handover.store as store_mod
    store = HandoverStore(tmp_path / 'hv')
    old_stamp = store.handover(_book('S1', ('A',))).stamp

    real_replace = os.replace

    def fail_pointer_replace(src, dst, *args, **kwargs):
        if str(dst).endswith('current.json'):
            raise OSError('boom-switch')
        return real_replace(src, dst, *args, **kwargs)

    monkeypatch.setattr(store_mod.os, 'replace', fail_pointer_replace)
    new_book = _book('S2', ('A', 'B'))
    with pytest.raises(OSError, match='boom-switch'):
        store.handover(new_book)
    monkeypatch.undo()

    current = store.load_current()
    assert current is not None and current.stamp == old_stamp


def test_overwritten_book_snapshot_survives_in_audit(tmp_path):
    store = HandoverStore(tmp_path / 'hv')
    first = _book('S1', ('OLD1', 'OLD2'))
    store.handover(first)
    second = _book('S2', ('NEW1',))
    store.handover(second)
    overwritten = store.overwritten_records()
    keys = {row['key'] for row in overwritten}
    assert {'OLD1', 'OLD2'} <= keys
    # 审计里能找到覆盖前的完整旧册
    superseded = [r for r in store.audit_log() if r['event'] == 'HANDOVER_SUPERSEDED']
    assert superseded and superseded[-1]['payload']['old_book']['stamp'] == first.stamp


def test_recover_from_corrupt_pointer_returns_last_committed(tmp_path):
    root = tmp_path / 'hv'
    store = HandoverStore(root)
    stamp = store.handover(_book('S1', ('A',))).stamp
    (root / 'current.json').write_text('{corrupt', encoding='utf-8')
    recovered = store.recover()
    assert recovered is not None and recovered.stamp == stamp
    assert store.load_current().stamp == stamp


def test_recover_from_audit_after_versions_removed(tmp_path):
    root = tmp_path / 'hv'
    store = HandoverStore(root)
    stamp = store.handover(_book('S1', ('A',))).stamp
    for version_file in (root / 'versions').glob('*.json'):
        version_file.unlink()
    (root / 'current.json').write_text(
        json.dumps({'version': 'versions/missing.json'}), encoding='utf-8')
    recovered = store.recover()
    assert recovered is not None and recovered.stamp == stamp


def test_store_reconciliation_is_balanced_for_normal_handover(tmp_path):
    store = HandoverStore(tmp_path / 'hv')
    store.handover(_book('S1'))
    result = store.reconcile()
    assert result.balanced, result.discrepancies
    assert bool(result) is True
    assert result['balanced'] is True


def test_memory_store_works_without_directory():
    store = HandoverStore()
    stamp = store.handover(_book('MEM')).stamp
    assert store.load_current().stamp == stamp
    store.record_receipt({'key': 'L'})
    assert len(store.pending_records()) == 1


def test_duplicate_verdicts_book_cannot_be_signed():
    verdict = adjudicate_order({'key': 'X', 'forecast': 1})
    broken = Book('S', (verdict, verdict), capacity=1)
    assert not broken.reconcile().balanced
    with pytest.raises(LedgerImbalance):
        broken.reconcile().raise_if_unbalanced()


def test_disposition_and_stamp_are_input_order_independent():
    rows = [order(k, forecast=f, receipts=[{'verified': True}])
            for k, f in [('C', 50), ('A', 40), ('B', 10)]]
    forward = build_book(rows, capacity=3, shift_id='S')
    backward = build_book(list(reversed(rows)), capacity=3, shift_id='S')
    assert forward.verdicts == backward.verdicts
    assert forward.released == backward.released == ('A', 'C')
    assert forward.stamp == backward.stamp


# ---------------------------------------------------------------------------
# 导入别名兼容
# ---------------------------------------------------------------------------

def test_alias_module_paths_resolve_to_implementation():
    import importlib
    for module_name in (
        'shelfhold.shift_handover.service',
        'shelfhold.waitlist_promotion.service',
        'shelfhold.handover.service',
        'shelfhold.promotion_roster.contracts',
        'shelfhold.shift_ledger.store',
    ):
        module = importlib.import_module(module_name)
        assert module is not None
    from shelfhold.handoff.store import HandoverStore as AliasStore
    assert AliasStore is HandoverStore
