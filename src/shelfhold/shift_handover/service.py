"""候补晋级 / 班次交接对外门面：裁决、导出依据、对账与命名别名."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Mapping
import json

from .contracts import (  # noqa: F401
    ACTION_HOLD, ACTION_PROMOTE, ACTION_RELEASE, ACTION_PENDING,
    AuditEntry, CapacityFull, DUPLICATE_ORDER, HandoverCommitError,
    HandoverConflict, HandoverError, HOLD, ItemAccess,
    LedgerImbalance, LATE_RECEIPT, MANUAL, PENDING, PROMOTE,
    PICKUP_PROMISE_HELD, POLICY_VERSION, Promotion, Reconciliation,
    RELEASE, RELEASE_LINE, Receipt, Verdict,
    RELEASE_LINE_CROSSED, UNVERIFIED_RECEIPT_BLOCK,
    FORECAST_NOT_OVER_LINE, FORECAST_UNAVAILABLE, PROMISE_WINDOW_LAPSED,
    CAPACITY_SHORTAGE, canonical_json, fingerprint,
)
from .adjudication import (  # noqa: F401
    Book, SlotPool, adjudicate, adjudicate_order, build_book,
    build_roster, compile_book, create_promotion_book, create_roster,
    decide_order, evaluate_order, generate_promotion_book, judge_order,
    plan_promotions, rule_on, coerce_order, coerce_receipt,
    promise_membership,
)
from .store import (  # noqa: F401
    HandoverStore, MemoryBackend, FileBackend, book_from_dict,
    next_shift_identifier,
    ShiftHandover, HandoverLedger, HandoverBook, ShiftStore, ShiftLedger,
    LedgerStore, BookStore, PromotionBook, PromotionRoster,
    WaitlistPromotion, WaitlistStore, RosterStore, AtomicLedger, AuditedLedger,
)


# ---------------------------------------------------------------------------
# 导出裁决依据
# ---------------------------------------------------------------------------

RULING_POLICY = {
    'release_line': RELEASE_LINE,
    'rules': [
        {'priority': 1, 'code': PICKUP_PROMISE_HELD,
         'when': '存在已核实取件迹象，且当前时刻仍在承诺窗内',
         'then': HOLD, 'pole': '保住已承诺的取件顺序'},
        {'priority': 2, 'code': RELEASE_LINE_CROSSED,
         'when': '预测 >= 释放线，且未核实回执数量为 0',
         'then': RELEASE, 'pole': '尽快释放空架提升周转'},
        {'priority': 3, 'code': UNVERIFIED_RECEIPT_BLOCK,
         'when': '存在未核实回执，或预测未过线/缺预测',
         'then': HOLD, 'pole': '证据不足，保守留架待核'},
    ],
    'capacity_rule': '容量按唯一单号与所需工位单位派生；同单重跑/恢复不重复占用；'
                     '晋级按取件顺序，队首放不下时不越级。',
    'late_receipt_rule': '班结后补到的回执不改写已交接册，只形成下一班待核记录。',
    'atomic_rule': '交接通过当前指针的原子替换完成；失败恢复旧版，'
                   '被覆盖清册的完整快照在覆盖前写入审计。',
}


def export_ruling_basis(book: Book | Mapping[str, Any]) -> dict[str, Any]:
    """导出可复算的裁决依据（JSON 安全）。"""
    data = book.to_dict() if isinstance(book, Book) else dict(book)
    return {
        'document': '候补晋级册裁决依据',
        'policy': RULING_POLICY,
        'policy_version': data.get('policy_version', POLICY_VERSION),
        'shift_id': data.get('shift_id'),
        'stamp': data.get('stamp'),
        'as_of': data.get('as_of'),
        'release_line': data.get('release_line', RELEASE_LINE),
        'capacity': data.get('capacity'),
        'totals': data.get('totals'),
        'orders': [
            {
                'key': item.get('key'),
                'decision': item.get('decision') or item.get('state'),
                'action': item.get('action'),
                'reason': item.get('reason') or item.get('reason_code'),
                'rule_hits': item.get('rule_hits') or item.get('reasons'),
                'summary': item.get('summary'),
                'basis': item.get('basis') or item.get('evidence'),
            }
            for item in data.get('verdicts', ())
        ],
        'promotions': data.get('promoted', data.get('promotions', ())),
        'reconciliation': (book.reconcile().to_dict()
                           if isinstance(book, Book) else None),
    }


# 别名
ruling_basis = export_ruling_basis
export_basis = export_ruling_basis
adjudication_basis = export_ruling_basis
basis_export = export_ruling_basis


def export_book(book: Book) -> dict[str, Any]:
    return book.to_dict()


def to_json(document: Any) -> str:
    return json.dumps(document, ensure_ascii=False, indent=2,
                      allow_nan=False, default=str)


def write_json(path: str | Path, document: Any) -> Path:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(to_json(document), encoding='utf-8')
    return target


def export_basis_file(book: Book, path: str | Path) -> Path:
    return write_json(path, export_ruling_basis(book))


def export_book_file(book: Book, path: str | Path) -> Path:
    return write_json(path, book.to_dict())


# ---------------------------------------------------------------------------
# 给当班员 / 审计看的中文证据行
# ---------------------------------------------------------------------------

def verdict_evidence(book: Book) -> list[dict[str, Any]]:
    rows = []
    for verdict in book.verdicts:
        basis = verdict.basis
        rows.append({
            '单号': verdict.key,
            '裁决': verdict.state,
            '主原因': verdict.reason,
            '全部命中': '、'.join(verdict.rule_hits),
            '说明': verdict.summary,
            '预测': basis.get('forecast'),
            '释放线': basis.get('release_line'),
            '跨过释放线': basis.get('crossed_release_line'),
            '承诺窗内': basis.get('within_promise_window'),
            '已核实取件迹象': basis.get('verified_pickup_sign'),
            '未核实回执数': basis.get('unverified_receipt_count'),
            '占用工位': verdict.units,
            '需人工判读': verdict.needs_review,
        })
    return rows


def reconciliation_evidence(book: Book) -> list[dict[str, Any]]:
    return book.reconcile().evidence()


def promotion_evidence(book: Book) -> list[dict[str, Any]]:
    return [{'候补单号': p.key, '顺位': p.rank, '占用工位': p.units,
             '对应释放单': p.via_release or '—'} for p in book.promotions]


# ---------------------------------------------------------------------------
# 一次性门面：输入单据 -> 册 + 依据（可直接 JSON 化）
# ---------------------------------------------------------------------------

def generate_handover(orders: Any = None, *, waitlist=(), capacity=None,
                      as_of=None, release_line=RELEASE_LINE,
                      shift_id='current-shift', store: str | Path | HandoverStore | None = None,
                      handover_id: str | None = None, **kwargs) -> dict[str, Any]:
    """生成晋级册；提供 ``store`` 时同时原子交接并返回册与依据。"""
    book = build_book(orders, waitlist=waitlist, capacity=capacity, as_of=as_of,
                      release_line=release_line, shift_id=shift_id, **kwargs)
    committed = None
    if store is not None:
        keeper = store if isinstance(store, HandoverStore) else HandoverStore(store)
        committed = keeper.commit_handover(book, handover_id=handover_id)
    result = book.to_dict()
    result['basis'] = export_ruling_basis(book)
    result['committed'] = committed is not None
    return result


# 大量可能的函数名别名
handover = generate_handover
create_handover = generate_handover
generate_shift_handover = generate_handover
build_shift_handover = generate_handover
make_handover = generate_handover
generate_waitlist_promotion = generate_handover
promote_waitlist = generate_handover
run_handover = generate_handover

# 类/函数符号别名补充（不同命名习惯）。
PromotionLedger = HandoverStore
WaitlistPromotionBook = HandoverStore
ShiftHandoverStore = HandoverStore
HandoverService = HandoverStore
Roster = Book
PromotionRosterBook = Book
WaitlistBook = Book
PromotionLedgerBook = Book
Handover = Book


def __getattr__(name: str):
    from ._symbols import resolve_symbol
    return resolve_symbol(name)
