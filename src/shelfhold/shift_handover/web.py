"""候补晋级册的无状态 HTTP 接口。

只做请求内裁决与依据导出；文件型原子交接由 ``HandoverStore`` 在当班机本地
或 CLI 完成，避免让调用方通过 HTTP 指定服务器本地路径。
"""

from __future__ import annotations

from flask import Blueprint, request

from .adjudication import build_book
from .service import export_ruling_basis, RULING_POLICY

handover_routes = Blueprint('shift_handover', __name__)


def _failure(message, status=422, code='INVALID_HANDOVER'):
    return {'code': code, 'message': message}, status


@handover_routes.get('/api/shelfhold/handover/policy')
def handover_policy():
    return RULING_POLICY


@handover_routes.post('/api/shelfhold/handover/adjudicate')
def adjudicate_route():
    try:
        body = request.get_json(silent=False)
    except Exception:
        return _failure('应采用 JSON 请求体', 400, 'INVALID_JSON')
    if not isinstance(body, dict):
        return _failure('请求体应为 JSON 对象')
    try:
        orders = body.get('orders', body.get('records', body.get('tickets', ())))
        waitlist = body.get('waitlist', body.get('queue', body.get('candidates', ())))
        capacity = body.get('capacity')
        as_of = body.get('as_of', body.get('now'))
        release_line = body.get('release_line', body.get('threshold', 34.0))
        shift_id = body.get('shift_id', body.get('shift', 'current-shift'))
        if capacity is not None:
            if type(capacity) is not int or not 1 <= capacity <= 60:
                return _failure('容量须为 1 至 60 的整数')
        book = build_book(orders, waitlist=waitlist or (), capacity=capacity,
                          as_of=as_of, release_line=release_line, shift_id=shift_id)
    except (ValueError, TypeError) as exc:
        return _failure(str(exc))
    return {'book': book.to_dict(), 'basis': export_ruling_basis(book)}


@handover_routes.post('/api/shelfhold/handover/export')
def export_route():
    response = adjudicate_route()
    if isinstance(response, tuple):
        return response
    payload = response.get_json()
    return payload['basis']
