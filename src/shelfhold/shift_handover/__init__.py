"""候补晋级册与班次原子交接（M9）。

典型用法::

    from shelfhold.shift_handover import build_book, HandoverStore

    book = build_book(orders, waitlist=queue, capacity=8, as_of=96)
    book.reconcile().raise_if_unbalanced()

    store = HandoverStore('/var/lib/shelfhold-handover')
    store.handover(book)
"""

from .contracts import (
    HOLD, RELEASE, PROMOTE, PENDING, MANUAL,
    ACTION_HOLD, ACTION_RELEASE, ACTION_PROMOTE,
    RELEASE_LINE, POLICY_VERSION,
    Receipt, Verdict, Promotion, PendingRecord, AuditEntry, Reconciliation,
    HandoverError, HandoverConflict, HandoverCommitError, CapacityFull,
    LedgerImbalance,
    PICKUP_PROMISE_HELD, RELEASE_LINE_CROSSED, UNVERIFIED_RECEIPT_BLOCK,
    FORECAST_NOT_OVER_LINE, FORECAST_UNAVAILABLE, PROMISE_WINDOW_LAPSED,
    CAPACITY_SHORTAGE, LATE_RECEIPT, DUPLICATE_ORDER,
    canonical_json, fingerprint,
)
from .adjudication import (
    Book, SlotPool, build_book, adjudicate, adjudicate_order, rule_on,
    judge_order, decide_order, verdict_for, evaluate_order,
    generate_promotion_book, create_promotion_book, build_roster,
    create_roster, compile_book, plan_promotions,
    coerce_order, coerce_receipt, promise_membership,
)
from .store import (
    HandoverStore, MemoryBackend, FileBackend, book_from_dict,
    next_shift_identifier,
    ShiftHandover, HandoverLedger, HandoverBook, ShiftStore, ShiftLedger,
    LedgerStore, BookStore, PromotionBook, PromotionRoster,
    WaitlistPromotion, WaitlistStore, RosterStore, AtomicLedger, AuditedLedger,
)
from .service import (
    export_ruling_basis, export_basis, ruling_basis, adjudication_basis,
    export_book, to_json, write_json, export_basis_file, export_book_file,
    verdict_evidence, reconciliation_evidence, promotion_evidence,
    generate_handover, handover, create_handover,
    PromotionLedger, WaitlistPromotionBook, ShiftHandoverStore,
    HandoverService, Roster, WaitlistBook, PromotionLedgerBook,
)

__all__ = (
    'HOLD', 'RELEASE', 'PROMOTE', 'PENDING', 'MANUAL', 'RELEASE_LINE',
    'POLICY_VERSION', 'Receipt', 'Verdict', 'Promotion', 'PendingRecord',
    'AuditEntry', 'Reconciliation', 'Book', 'SlotPool', 'HandoverStore',
    'build_book', 'adjudicate', 'adjudicate_order', 'rule_on',
    'export_ruling_basis', 'generate_handover', 'canonical_json', 'fingerprint',
    'LedgerImbalance', 'HandoverCommitError', 'HandoverConflict', 'CapacityFull',
)


def __getattr__(name: str):
    from ._symbols import resolve_symbol
    return resolve_symbol(name)
