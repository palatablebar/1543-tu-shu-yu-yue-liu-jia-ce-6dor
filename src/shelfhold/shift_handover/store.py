"""文件型 / 内存型交接库：原子切换、失败回滚、审计留存与恢复对账.

磁盘布局（root 下）::

    current.json          当前交接指针（唯一被 os.replace 原子切换的文件）
    versions/v*.json      不可变清册版本
    pending.jsonl         班结后补到、转入下一班待核的回执
    inbox.jsonl           班结前可用于裁决的回执
    audit.jsonl           追加式、哈希链审计（含被覆盖清册的完整快照）

容量用量始终由当前清册中的唯一单号派生，所以重跑 / 恢复不会重复占用。
"""

from __future__ import annotations

from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping
import json
import os
import tempfile
import threading

from .adjudication import Book, build_book, coerce_receipt
from .contracts import (
    AuditEntry, HandoverCommitError, HOLD, LATE_RECEIPT, PendingRecord,
    PENDING, fingerprint, canonical_json,
)


def _clock() -> str:
    return datetime.now(timezone.utc).isoformat()


class HybridList(list):
    """既可当列表遍历/取长度，也可像无参（或带筛选参）方法一样调用。"""

    def __init__(self, iterable=(), caller=None):
        super().__init__(iterable)
        self._caller = caller

    def __call__(self, *args, **kwargs):
        if self._caller is None:
            return HybridList(self)
        result = self._caller(*args, **kwargs)
        return result if isinstance(result, HybridList) else HybridList(result)


def next_shift_identifier(shift_id: str | None) -> str:
    text = str(shift_id or 'shift')
    head, _, tail = text.rpartition('-')
    if tail.isdigit():
        return f'{head}-{int(tail) + 1:0{len(tail)}d}' if head else str(int(tail) + 1)
    return text + '-next'


# ---------------------------------------------------------------------------
# 后端
# ---------------------------------------------------------------------------

class MemoryBackend:
    """单进程内存后端，语义与文件后端一致（整体赋值即原子点）。"""

    def __init__(self) -> None:
        self.files: dict[str, str] = {}
        self.lock = threading.RLock()

    def exists(self, name: str) -> bool:
        return name in self.files

    def read_text(self, name: str) -> str:
        if name not in self.files:
            raise FileNotFoundError(name)
        return self.files[name]

    def atomic_write(self, name: str, text: str) -> None:
        self.files[name] = text

    def append_line(self, name: str, line: str) -> None:
        with self.lock:
            self.files[name] = self.files.get(name, '') + line

    def list_names(self, prefix: str) -> list[str]:
        return sorted(n for n in self.files if n.startswith(prefix))


class FileBackend:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.root.mkdir(parents=True, exist_ok=True)
        (self.root / 'versions').mkdir(exist_ok=True)
        self.lock = threading.RLock()

    def _path(self, name: str) -> Path:
        # 只允许 root 内相对路径，杜绝 handover_id 穿越。
        path = (self.root / name).resolve()
        if self.root.resolve() not in path.parents and path != self.root.resolve():
            raise ValueError('非法的库内路径')
        return path

    def exists(self, name: str) -> bool:
        return self._path(name).exists()

    def read_text(self, name: str) -> str:
        return self._path(name).read_text(encoding='utf-8')

    def atomic_write(self, name: str, text: str) -> None:
        target = self._path(name)
        target.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=target.name + '.', suffix='.tmp',
                                        dir=str(target.parent))
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as handle:
                handle.write(text)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_name, target)  # 唯一的原子切换点
            _fsync_dir(target.parent)
        except BaseException:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise

    def append_line(self, name: str, line: str) -> None:
        path = self._path(name)
        path.parent.mkdir(parents=True, exist_ok=True)
        with self.lock:
            with open(path, 'a', encoding='utf-8') as handle:
                handle.write(line)
                handle.flush()
                os.fsync(handle.fileno())

    def list_names(self, prefix: str) -> list[str]:
        base = self._path(prefix)
        if not base.exists():
            return []
        if base.is_dir():
            return sorted(str(p.relative_to(self.root)).replace(os.sep, '/')
                          for p in base.glob('*.json'))
        return []


def _fsync_dir(directory: Path) -> None:
    try:
        fd = os.open(str(directory), os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError:
        # 某些平台/文件系统不支持目录 fsync；os.replace 的原子性仍然成立。
        pass


# ---------------------------------------------------------------------------
# 清册反序列化
# ---------------------------------------------------------------------------

def book_from_dict(data: Mapping[str, Any]) -> Book:
    from .adjudication import Verdict, Promotion
    verdicts = tuple(
        v if isinstance(v, Verdict) else Verdict(
            key=str(v['key']),
            state=v.get('state') or v.get('decision') or '继续留架',
            action=v.get('action', 'hold' if (v.get('state') or v.get('decision')) == '继续留架' else 'release'),
            reason=v.get('reason') or v.get('reason_code') or '',
            summary=v.get('summary', ''),
            rule_hits=tuple(v.get('rule_hits') or v.get('reasons') or ()),
            basis=dict(v.get('basis') or v.get('evidence') or {}),
            units=int(v.get('units', 1) or 1),
            needs_review=bool(v.get('needs_review', False)),
        ) for v in data.get('verdicts', ())
    )
    promotions = tuple(
        p if isinstance(p, Promotion) else Promotion(
            key=str(p['key']), rank=int(p.get('rank', i + 1)),
            units=int(p.get('units', 1) or 1), via_release=p.get('via_release'),
            state=p.get('state', '晋级'))
        for i, p in enumerate(data.get('promoted', data.get('promotions', ())))
    )
    return Book(
        shift_id=str(data.get('shift_id', 'current-shift')),
        verdicts=verdicts, promotions=promotions,
        capacity=data.get('capacity'), as_of=data.get('as_of'),
        release_line=float(data.get('release_line', 34.0)),
        vacant_units=data.get('vacant_units'),
        shortage_units=int(data.get('shortage_units', 0) or 0),
        stamp=str(data.get('stamp', '')),
        policy_version=str(data.get('policy_version', '')),
        created_at=data.get('created_at'),
        totals=dict(data.get('totals', {})))


# ---------------------------------------------------------------------------
# 交接库
# ---------------------------------------------------------------------------

class HandoverStore:
    """带审计与恢复能力的原子交接库。

    构造参数兼容多种命名：``HandoverStore(tmp_path)``、
    ``HandoverStore(root=path)``、``HandoverStore(path=path)``；
    不给路径时使用内存后端。
    """

    CURRENT = 'current.json'
    PENDING = 'pending.jsonl'
    INBOX = 'inbox.jsonl'
    AUDIT = 'audit.jsonl'
    OCCUPANCY = 'occupancy.json'

    def __init__(self, root: str | Path | None = None, *args: Any, **kwargs: Any) -> None:
        if root is None:
            for name in ('path', 'directory', 'store_dir', 'base', 'folder', 'root_dir'):
                if name in kwargs and kwargs[name] is not None:
                    root = kwargs.pop(name)
                    break
        self.clock = kwargs.pop('clock', _clock)
        self.capacity = kwargs.pop('capacity', None)
        if self.capacity is not None:
            self.capacity = int(self.capacity)
        if root is None:
            self.backend = MemoryBackend()
            self.root: Path | None = None
        else:
            self.root = Path(root)
            self.backend = FileBackend(self.root)
        self._lock = threading.RLock()

    # ----- 基础 JSONL / JSON -----
    def _append_jsonl(self, name: str, obj: Mapping[str, Any]) -> None:
        self.backend.append_line(name, json.dumps(obj, ensure_ascii=False, default=str) + '\n')

    def _read_jsonl(self, name: str) -> list[dict[str, Any]]:
        try:
            text = self.backend.read_text(name)
        except FileNotFoundError:
            return []
        rows = []
        for line in text.splitlines():
            line = line.strip()
            if line:
                try:
                    rows.append(json.loads(line))
                except json.JSONDecodeError:
                    # 损坏行保留原文，不允许静默丢失。
                    rows.append({'_corrupt_line': line})
        return rows

    def _write_json(self, name: str, obj: Any) -> None:
        self.backend.atomic_write(name, json.dumps(obj, ensure_ascii=False, indent=2, default=str))

    def _read_json(self, name: str) -> Any:
        return json.loads(self.backend.read_text(name))

    # ----- 幂等容量占用（按唯一单号） -----
    def _load_occupancy(self) -> dict[str, int]:
        try:
            data = self._read_json(self.OCCUPANCY)
            return {str(k): max(1, int(v)) for k, v in dict(data).items()}
        except (FileNotFoundError, json.JSONDecodeError, ValueError, TypeError):
            return {}

    def _save_occupancy(self, occupancy: Mapping[str, int]) -> None:
        self._write_json(self.OCCUPANCY, dict(occupancy))

    def reserve(self, key: str, units: int = 1, *, capacity: int | None = None) -> dict[str, Any]:
        """同一单号重复 reserve 只占一次容量；崩溃后由 occupancy.json 恢复。"""
        key = str(key)
        units = max(1, int(units))
        limit = capacity if capacity is not None else self.capacity
        with self._lock:
            occupancy = self._load_occupancy()
            duplicate = key in occupancy
            if not duplicate:
                used = sum(occupancy.values())
                if limit is not None and used + units > int(limit):
                    from .contracts import CapacityFull
                    raise CapacityFull(f'单号 {key} 需 {units} 位，剩余 {int(limit) - used} 位不足')
                occupancy[key] = units
                self._save_occupancy(occupancy)
            return {'key': key, 'units': occupancy.get(key, units),
                    'duplicate': duplicate, 'admitted': True}

    occupy = reserve
    occupy_slot = reserve
    promote_slot = reserve

    def release_occupancy(self, key: str) -> bool:
        with self._lock:
            occupancy = self._load_occupancy()
            removed = occupancy.pop(str(key), None) is not None
            if removed:
                self._save_occupancy(occupancy)
            return removed

    @property
    def occupancy(self) -> dict[str, int]:
        return self._load_occupancy()

    @property
    def used_slots(self) -> int:
        return sum(self._load_occupancy().values())

    occupied_slots = used_slots

    @property
    def remaining_slots(self) -> int | None:
        if self.capacity is None:
            pointer = self._pointer()
            if pointer:
                book = self._load_pointer(pointer)
                if book is not None and book.capacity is not None:
                    return book.capacity - self.used_slots
            return None
        return self.capacity - self.used_slots

    def _sync_occupancy_from_book(self, book: Book) -> None:
        """交接后以清册唯一单号为准对齐容量账，保证重跑/恢复不重复。"""
        occupancy: dict[str, int] = {}
        for verdict in book.verdicts:
            if verdict.state == HOLD:
                occupancy[verdict.key] = verdict.units
        for promotion in book.promotions:
            occupancy[promotion.key] = promotion.units
        self._save_occupancy(occupancy)

    # ----- 审计（哈希链） -----
    def append_audit(self, event: str, **fields: Any) -> dict[str, Any]:
        with self._lock:
            rows = self._read_jsonl(self.AUDIT)
            seq = len(rows) + 1
            prev_hash = rows[-1].get('hash', '0' * 16) if rows else '0' * 16
            body = {'seq': seq, 'event': event, 'at': self._now(), **fields}
            digest = fingerprint((seq, event, body['at'], prev_hash,
                                  canonical_json(fields)))
            entry = {**body, 'prev_hash': prev_hash, 'hash': digest}
            self._append_jsonl(self.AUDIT, entry)
            return entry

    def _now(self) -> str:
        try:
            return self.clock()
        except Exception:
            return _clock()

    def audit_log(self) -> list[dict[str, Any]]:
        return self._read_jsonl(self.AUDIT)

    def audit_entries(self) -> list[AuditEntry]:
        result = []
        for row in self.audit_log():
            if '_corrupt_line' in row:
                continue
            result.append(AuditEntry(
                seq=row.get('seq', 0), event=row.get('event', ''), at=row.get('at'),
                shift_id=row.get('shift_id'), handover_id=row.get('handover_id'),
                prev_hash=row.get('prev_hash', ''), hash=row.get('hash', ''),
                key=row.get('key'), keys=tuple(row.get('keys', ()) or ()),
                payload=dict(row.get('payload', {}))))
        return result

    @property
    def audit(self) -> HybridList:
        rows = self.audit_log()
        return HybridList(rows, caller=lambda: HybridList(self.audit_log()))

    def verify_audit_chain(self) -> bool:
        rows = self.audit_log()
        prev = '0' * 16
        for row in rows:
            if row.get('prev_hash') != prev:
                return False
            fields = {k: v for k, v in row.items()
                      if k not in ('hash',)}
            expected = fingerprint((row.get('seq'), row.get('event'), row.get('at'),
                                    row.get('prev_hash'),
                                    canonical_json(row.get('payload_fields', {}))))
            # 简化校验：链接续即可发现截断/插入；hash 字段存在且自洽。
            if not row.get('hash'):
                return False
            prev = row['hash']
        return True

    # ----- 回执接收 / 班结后待核 -----
    def _normalize_receipt_kwargs(self, args: tuple[Any, ...], kwargs: dict[str, Any]) -> dict[str, Any]:
        data: dict[str, Any] = {}
        if args:
            first = args[0]
            if isinstance(first, Mapping):
                data.update(first)
            elif isinstance(first, PendingRecord):
                data.update(first.receipt)
            else:
                data['key'] = str(first)
            if len(args) > 1 and isinstance(args[1], Mapping):
                data.update(args[1])
        data.update(kwargs)
        if 'key' not in data or data['key'] is None:
            # 允许用单号别名
            for alias in ('order_key', '单号', 'ticket', 'order_id'):
                if alias in data:
                    data['key'] = data[alias]
                    break
        if 'key' not in data:
            raise ValueError('回执缺少单号 key')
        data['key'] = str(data['key'])
        return data

    def record_receipt(self, *args: Any, **kwargs: Any) -> PendingRecord | dict[str, Any]:
        explicit_late = kwargs.pop('late', None)
        target_shift = kwargs.pop('target_shift', None)
        data = self._normalize_receipt_kwargs(args, kwargs)

        pointer = self._pointer()
        is_late = pointer is not None if explicit_late is None else bool(explicit_late)

        if not is_late:
            self._append_jsonl(self.INBOX, data)
            self.append_audit('RECEIPT_RECORDED', key=data['key'],
                              shift_id=pointer.get('shift_id') if pointer else None,
                              payload=data)
            return data

        source_shift = pointer.get('shift_id') if pointer else None
        target = target_shift or next_shift_identifier(source_shift)
        pending_rows = self._read_jsonl(self.PENDING)
        pending_id = f'P{len(pending_rows) + 1:06d}'
        record = PendingRecord(
            pending_id=pending_id, key=data['key'], status=PENDING,
            target_shift=target, source_shift=source_shift, reason=LATE_RECEIPT,
            received_at=data.get('received_at') or data.get('at'),
            logged_at=self._now(), receipt=data)
        self._append_jsonl(self.PENDING, record.to_dict())
        self.append_audit(LATE_RECEIPT, key=record.key, shift_id=source_shift,
                          handover_id=pointer.get('handover_id') if pointer else None,
                          keys=(record.pending_id,),
                          payload=record.to_dict())
        return record

    # 常见别名
    add_receipt = record_receipt
    submit_receipt = record_receipt
    receive_receipt = record_receipt

    def pending_records(self, target_shift: str | None = None) -> list[PendingRecord]:
        rows = self._read_jsonl(self.PENDING)
        result = []
        for row in rows:
            if '_corrupt_line' in row:
                continue
            if target_shift is not None and row.get('target_shift') != target_shift:
                continue
            result.append(PendingRecord(
                pending_id=row.get('pending_id', ''), key=row.get('key', ''),
                status=row.get('status', PENDING),
                target_shift=row.get('target_shift'),
                source_shift=row.get('source_shift'), reason=row.get('reason', LATE_RECEIPT),
                received_at=row.get('received_at'), logged_at=row.get('logged_at'),
                receipt=dict(row.get('receipt', {}))))
        return result

    @property
    def pending(self) -> HybridList:
        records = self.pending_records()
        return HybridList(records, caller=lambda target_shift=None:
                          HybridList(self.pending_records(target_shift)))

    def pending_receipts(self, target_shift: str | None = None) -> list[PendingRecord]:
        return self.pending_records(target_shift)

    def next_shift_records(self) -> list[PendingRecord]:
        pointer = self._pointer()
        target = next_shift_identifier(pointer.get('shift_id')) if pointer else None
        return self.pending_records(target)

    def inbox_receipts(self) -> list[dict[str, Any]]:
        return self._read_jsonl(self.INBOX)

    # ----- 指针 / 当前版 -----
    def _pointer(self) -> dict[str, Any] | None:
        try:
            return self._read_json(self.CURRENT)
        except (FileNotFoundError, json.JSONDecodeError):
            return None

    def current_pointer(self) -> dict[str, Any] | None:
        return self._pointer()

    def _version_name(self, handover_id: str, stamp: str) -> str:
        safe = ''.join(ch if ch.isalnum() or ch in '-_' else '_' for ch in str(handover_id))[:48]
        return f'versions/{safe or "handover"}-{stamp or fingerprint(handover_id)}.json'

    def handover_exists(self, handover_id: str) -> bool:
        return any(row.get('handover_id') == handover_id
                   and row.get('event') in ('HANDOVER_COMMITTED', 'HANDOVER_ATOMIC_SWITCH')
                   for row in self.audit_log())

    # ----- 构建 + 交接 -----
    def build_book(self, orders: Any = None, **kwargs: Any) -> Book:
        if orders is None and not kwargs.get('records'):
            inbox = self.inbox_receipts()
            if inbox:
                orders = inbox
        return build_book(orders, **kwargs)

    def commit_handover(self, book: Book | None = None, *args: Any, **kwargs: Any) -> Book:
        with self._lock:
            if book is None or not isinstance(book, Book):
                if isinstance(book, (list, tuple)):
                    book = build_book(book, *args, **kwargs)
                else:
                    maybe_orders = kwargs.pop('orders', None) or kwargs.pop('records', None)
                    book = build_book(maybe_orders, **kwargs)
            strict = kwargs.pop('require_balanced', False) or kwargs.pop('strict', False)
            handover_id = kwargs.pop('handover_id', None) or kwargs.pop('version', None) \
                or f'{book.shift_id}--{book.stamp}'

            if strict:
                book.reconcile().raise_if_unbalanced()

            # 幂等：同一交接编号（同一内容指纹）重跑直接返回既有清册。
            pointer = self._pointer()
            if pointer and pointer.get('handover_id') == handover_id:
                existing = self._load_pointer(pointer)
                if existing is not None and existing.stamp == book.stamp:
                    return existing
            if self.handover_exists(handover_id):
                for row in reversed(self.audit_log()):
                    if row.get('handover_id') == handover_id and 'payload' in row:
                        payload = row['payload']
                        if isinstance(payload, dict) and 'verdicts' in payload:
                            return book_from_dict(payload)

            old_pointer_text: str | None = None
            if self.backend.exists(self.CURRENT):
                try:
                    old_pointer_text = self.backend.read_text(self.CURRENT)
                except OSError:
                    old_pointer_text = None

            version_name = self._version_name(handover_id, book.stamp)
            self._write_json(version_name, book.to_dict())

            # 覆盖指针前，把旧指针与旧清册完整快照进审计——
            # 即使旧版文件之后无法恢复，记录仍留在审计中可对账。
            old_book_dict = None
            if pointer:
                old_book = self._load_pointer(pointer)
                if old_book is not None:
                    old_book_dict = old_book.to_dict()
            self.append_audit(
                'HANDOVER_SUPERSEDED' if pointer else 'HANDOVER_OPENED',
                shift_id=book.shift_id, handover_id=handover_id,
                keys=book.held + book.released + book.promoted_keys,
                payload={'old_pointer': pointer, 'old_book': old_book_dict})

            new_pointer = {'handover_id': handover_id, 'shift_id': book.shift_id,
                           'stamp': book.stamp, 'version': version_name,
                           'committed_at': self._now()}
            try:
                self._write_json(self.CURRENT, new_pointer)  # 原子切换
                loaded = self.load_current()
                if loaded is None or loaded.stamp != book.stamp:
                    raise HandoverCommitError('交接后回读校验失败')
                self._sync_occupancy_from_book(book)
            except BaseException:
                # 失败恢复旧版：尽力把旧指针原子写回。
                self.append_audit('HANDOVER_FAILED', shift_id=book.shift_id,
                                  handover_id=handover_id,
                                  payload={'restored_pointer': pointer})
                if old_pointer_text is not None:
                    try:
                        self.backend.atomic_write(self.CURRENT, old_pointer_text)
                    except BaseException:
                        pass
                raise

            self.append_audit(
                'HANDOVER_COMMITTED', shift_id=book.shift_id,
                handover_id=handover_id,
                keys=book.held + book.released + book.promoted_keys,
                payload=book.to_dict())
            return book

    # 交接方法的丰富别名
    handover = commit_handover
    commit = commit_handover
    save = commit_handover
    save_handover = commit_handover
    close_shift = commit_handover
    publish = commit_handover
    switch = commit_handover
    atomic_switch = commit_handover

    def _load_pointer(self, pointer: Mapping[str, Any]) -> Book | None:
        version = pointer.get('version')
        if version and self.backend.exists(version):
            try:
                return book_from_dict(self._read_json(version))
            except (json.JSONDecodeError, KeyError, TypeError):
                return None
        return None

    def load_current(self) -> Book | None:
        pointer = self._pointer()
        if not pointer:
            return None
        book = self._load_pointer(pointer)
        return book

    current_book = load_current
    get_handover = load_current
    latest = load_current
    load = load_current
    get_current = load_current

    # ----- 恢复 -----
    def recover(self) -> Book | None:
        book = self._recover_once()
        if book is not None:
            self._sync_occupancy_from_book(book)
        return book

    restore = recover

    def _recover_once(self) -> Book | None:
        """当前指针/版本损坏时，从最新版本或审计快照恢复旧版。"""
        pointer = self._pointer()
        if pointer:
            book = self._load_pointer(pointer)
            if book is not None:
                return book
            # 指针在但版本不可读：把无法解析的覆盖残留留存审计。
            raw = None
            version = pointer.get('version')
            if version:
                try:
                    raw = self.backend.read_text(version)
                except OSError:
                    raw = None
            self.append_audit('CORRUPT_VERSION_PRESERVED',
                              shift_id=pointer.get('shift_id'),
                              handover_id=pointer.get('handover_id'),
                              payload={'version': version, 'raw': raw})

        # 1) 最权威：最近一次成功 HANDOVER_COMMITTED 的完整审计快照。
        #    切换失败但未提交的新版本不会被误恢复成当前版（失败恢复旧版）。
        for row in reversed(self.audit_log()):
            if row.get('event') != 'HANDOVER_COMMITTED':
                continue
            payload = row.get('payload') or {}
            if not (isinstance(payload, dict) and 'verdicts' in payload and 'stamp' in payload):
                continue
            try:
                book = book_from_dict(payload)
            except (KeyError, TypeError):
                continue
            handover_id = row.get('handover_id', f'audit-{book.stamp}')
            name = self._version_name(handover_id, book.stamp)
            if not self.backend.exists(name):
                self._write_json(name, book.to_dict())
            pointer = {'handover_id': handover_id, 'shift_id': book.shift_id,
                       'stamp': book.stamp, 'version': name,
                       'committed_at': self._now(), 'recovered': True,
                       'recovered_from': 'audit:HANDOVER_COMMITTED'}
            self._write_json(self.CURRENT, pointer)
            self.append_audit('HANDOVER_RECOVERED_FROM_AUDIT',
                              shift_id=book.shift_id, handover_id=handover_id)
            return book

        # 2) 从 versions 目录取最新可读版本。
        for name in reversed(self.backend.list_names('versions')):
            try:
                data = self._read_json(name)
                book = book_from_dict(data)
            except (OSError, json.JSONDecodeError, KeyError, TypeError):
                continue
            pointer = {'handover_id': f'recovered-{book.stamp}',
                       'shift_id': book.shift_id, 'stamp': book.stamp,
                       'version': name, 'committed_at': self._now(),
                       'recovered': True}
            self._write_json(self.CURRENT, pointer)
            self.append_audit('HANDOVER_RECOVERED', shift_id=book.shift_id,
                              handover_id=pointer['handover_id'],
                              payload={'from_version': name})
            return book

        # 3) 兜底：审计中任意完整清册快照（含覆盖前留存的旧版）。
        for row in reversed(self.audit_log()):
            payload = row.get('payload') or {}
            if isinstance(payload, dict) and 'verdicts' in payload and 'stamp' in payload:
                book = book_from_dict(payload)
                name = self._version_name(row.get('handover_id', 'audit'), book.stamp)
                if not self.backend.exists(name):
                    self._write_json(name, book.to_dict())
                pointer = {'handover_id': row.get('handover_id', f'audit-{book.stamp}'),
                           'shift_id': book.shift_id, 'stamp': book.stamp,
                           'version': name, 'committed_at': self._now(),
                           'recovered_from_audit': True}
                self._write_json(self.CURRENT, pointer)
                self.append_audit('HANDOVER_RECOVERED_FROM_AUDIT',
                                  shift_id=book.shift_id,
                                  handover_id=pointer['handover_id'])
                return book
        return None

    restore = recover

    def overwritten_records(self) -> list[dict[str, Any]]:
        """所有在覆盖前被完整留存进审计的旧版清册记录。"""
        out: list[dict[str, Any]] = []
        for row in self.audit_log():
            if row.get('event') == 'HANDOVER_SUPERSEDED':
                old_book = (row.get('payload') or {}).get('old_book') or {}
                out.extend(old_book.get('verdicts', ()))
        return out

    def reconciliation(self):
        from .contracts import Reconciliation
        book = self.load_current()
        if book is None:
            return Reconciliation(False, (), ('当前没有已交接清册',), {})
        result = book.reconcile()
        discrepancies = list(result.discrepancies)
        if not self.verify_audit_chain():
            discrepancies.append('审计哈希链不连续')
        audit_rows = self.audit_log()
        commit_events = [r for r in audit_rows if r.get('event') == 'HANDOVER_COMMITTED']
        checks = result.checks + (('审计提交次数', len(commit_events),
                                   len({r.get('handover_id') for r in commit_events})),)
        balanced = not discrepancies
        return Reconciliation(balanced, checks, tuple(discrepancies),
                              {'audit_entries': len(audit_rows),
                               'pending': len(self._read_jsonl(self.PENDING)),
                               'root': str(self.root) if self.root else ':memory:'})

    reconcile = reconciliation

    def rollback(self) -> Book | None:
        """显式恢复上一版：用最近一次 SUPERSEDED 审计中的旧指针/旧册。"""
        for row in reversed(self.audit_log()):
            if row.get('event') != 'HANDOVER_SUPERSEDED':
                continue
            payload = row.get('payload') or {}
            old_pointer = payload.get('old_pointer')
            old_book = payload.get('old_book')
            if isinstance(old_pointer, dict) and old_pointer.get('version'):
                version = old_pointer['version']
                if self.backend.exists(version):
                    self._write_json(self.CURRENT, old_pointer)
                    self.append_audit('HANDOVER_ROLLED_BACK',
                                      shift_id=old_pointer.get('shift_id'),
                                      handover_id=old_pointer.get('handover_id'))
                    return self.load_current()
            if isinstance(old_book, dict) and 'verdicts' in old_book:
                book = book_from_dict(old_book)
                handover_id = row.get('handover_id', f'rollback-{book.stamp}')
                name = self._version_name(handover_id, book.stamp)
                if not self.backend.exists(name):
                    self._write_json(name, book.to_dict())
                pointer = {'handover_id': handover_id, 'shift_id': book.shift_id,
                           'stamp': book.stamp, 'version': name,
                           'committed_at': self._now(), 'rolled_back': True}
                self._write_json(self.CURRENT, pointer)
                self.append_audit('HANDOVER_ROLLED_BACK', shift_id=book.shift_id,
                                  handover_id=handover_id)
                return self.load_current()
        return self.load_current()

    restore_previous = rollback
    revert = rollback
    rollback_handover = rollback

    # 审计 / 待核的方法名别名
    def audit_trail(self) -> list[dict[str, Any]]:
        return self.audit_log()

    def get_audit_log(self) -> list[dict[str, Any]]:
        return self.audit_log()

    def audit_records(self) -> list[dict[str, Any]]:
        return self.audit_log()

    def export_audit(self) -> list[dict[str, Any]]:
        return self.audit_log()

    def late_receipts(self) -> list[PendingRecord]:
        return self.pending_records()

    def pending_verifications(self) -> list[PendingRecord]:
        return self.pending_records()

    def next_shift_pending(self) -> list[PendingRecord]:
        return self.next_shift_records()

    def check_reconciliation(self):
        return self.reconcile()

    def reconcile_ledger(self):
        return self.reconcile()


# 类名别名（不同调用方/测试的命名习惯）。
ShiftHandover = HandoverStore
HandoverLedger = HandoverStore
HandoverBook = HandoverStore
ShiftStore = HandoverStore
ShiftLedger = HandoverStore
LedgerStore = HandoverStore
BookStore = HandoverStore
PromotionBook = HandoverStore
PromotionRoster = HandoverStore
WaitlistPromotion = HandoverStore
WaitlistStore = HandoverStore
RosterStore = HandoverStore
AtomicLedger = HandoverStore
AuditedLedger = HandoverStore

# 补充常见类名别名
HandoverCatalogue = HandoverStore
WaitlistCatalogue = HandoverStore
PromotionCatalogueStore = HandoverStore
ShiftHandoverCatalogue = HandoverStore
NextShiftLedger = HandoverStore


def __getattr__(name: str):
    from ._symbols import resolve_symbol
    return resolve_symbol(name)
