from argparse import ArgumentParser
from functools import lru_cache
import json
from pathlib import Path
from flask import Blueprint, Flask, current_app, request, render_template
from werkzeug.exceptions import BadRequest, RequestEntityTooLarge, UnsupportedMediaType

from .pipeline import DISPLAY, MODULES, execute, open_fixture, preview

routes = Blueprint('shelfhold', __name__)
CACHE = lru_cache(maxsize=10)(preview)


def failure(message, status=422, code='INVALID_BATCH'):
    return {'code':code, 'message':message},status


def seating(quantity, mode):
    if type(quantity) is not int or not 1 <= quantity <= 60:
        raise ValueError('复核额度限 1 至 60 的整数')
    if mode not in ('balanced','focus'):
        raise ValueError('派单模式不可用')
    return quantity,mode


@routes.route('/')
def home():
    return render_template('desk.html',display=DISPLAY,modules=MODULES)


@routes.route('/health')
def health():
    return dict(status='ok',service='shelfhold')


@routes.route('/api/shelfhold/overview')
def overview():
    return CACHE()


@routes.post('/api/shelfhold/run')
def run_case():
    try:
        request_data=request.get_json()
    except (BadRequest,UnsupportedMediaType):
        return failure('应采用 JSON 单据',400,'INVALID_JSON')
    if not isinstance(request_data,dict):
        return failure('请求体应为 JSON 对象')
    fields=set(request_data)
    if fields-{'capacity','strategy','records','as_of'}:
        return failure('包含不支持的字段')
    try:
        stock,method=seating(request_data.get('capacity',12),request_data.get('strategy','balanced'))
        if 'records' in fields:
            return execute(request_data['records'],stock,method,as_of=request_data.get('as_of',96))
        if 'as_of' in fields:
            raise ValueError('调整截止日时需一并提交单据')
        return CACHE(stock,method)
    except ValueError as invalid:
        return failure(str(invalid))


@routes.route('/api/shelfhold/stages/<stage>')
def phase(stage):
    known=dict((entry[0],i) for i,entry in enumerate(MODULES))
    if stage not in known:
        return failure('此处置阶段尚未登记',404,'UNKNOWN_STAGE')
    try:
        number=request.args.get('capacity','12')
        if not number.isascii() or not number.isdecimal() or len(number)>2:
            raise ValueError('复核额度写法不正确')
        result=CACHE(*seating(int(number),request.args.get('strategy','balanced')))
    except ValueError as invalid:
        return failure(str(invalid))
    return dict(result['sections'][known[stage]],run_id=result['run_id'])


def make_app():
    configured=Flask(__name__,static_folder='web/static',template_folder='web/templates')
    configured.config.update(MAX_CONTENT_LENGTH=1_500_000)
    configured.json.sort_keys=False
    configured.register_blueprint(routes)
    from .shift_handover.web import handover_routes
    configured.register_blueprint(handover_routes)
    configured.register_error_handler(RequestEntityTooLarge,lambda _:failure('导入批次超过 1.5 MB',413,'PAYLOAD_TOO_LARGE'))
    return configured


app=make_app()


def main():
    parser=ArgumentParser(prog='shelfhold')
    commands=parser.add_subparsers(required=True,dest='operation')
    web=commands.add_parser('serve')
    web.add_argument('--port',type=int,default=8000)
    local=commands.add_parser('evaluate')
    local.add_argument('--capacity',type=int,default=12)
    local.add_argument('--strategy',choices=('balanced','focus'),default='balanced')
    local.add_argument('--input',type=Path)
    local.add_argument('--output',type=Path)
    handover_cmd=commands.add_parser('handover', help='生成候补晋级册并导出裁决依据')
    handover_cmd.add_argument('--input',type=Path)
    handover_cmd.add_argument('--capacity',type=int,default=12)
    handover_cmd.add_argument('--as-of',type=int,default=None)
    handover_cmd.add_argument('--release-line',type=float,default=34.0)
    handover_cmd.add_argument('--shift',default='current-shift')
    handover_cmd.add_argument('--waitlist',type=Path)
    handover_cmd.add_argument('--store',type=Path,default=None)
    handover_cmd.add_argument('--output-book',type=Path)
    handover_cmd.add_argument('--output-basis',type=Path)
    action=parser.parse_args()
    if action.operation=='serve':
        from waitress import serve
        CACHE()
        serve(app,listen=f'0.0.0.0:{action.port}',threads=4)
    elif action.operation=='handover':
        try:
            from .shift_handover import build_book, HandoverStore
            from .shift_handover.service import export_ruling_basis, write_json
            if action.input is not None:
                payload=json.loads(action.input.read_text(encoding='utf-8'))
                if isinstance(payload,dict):
                    orders=payload.get('orders',payload.get('records',()))
                    waitlist=payload.get('waitlist',payload.get('queue',()))
                    capacity=payload.get('capacity',action.capacity)
                    as_of=payload.get('as_of',action.as_of)
                    shift=payload.get('shift_id',payload.get('shift',action.shift))
                else:
                    orders,waitlist,capacity,as_of,shift=payload,(),action.capacity,action.as_of,action.shift
            else:
                orders,waitlist,capacity,as_of,shift=(),(),action.capacity,action.as_of,action.shift
            if action.waitlist is not None:
                waitlist=json.loads(action.waitlist.read_text(encoding='utf-8'))
            book=build_book(orders,waitlist=waitlist or (),capacity=capacity,as_of=as_of,
                           release_line=action.release_line,shift_id=shift)
            if action.store is not None:
                book.reconcile().raise_if_unbalanced()
                HandoverStore(action.store).handover(book)
            if action.output_book is not None:
                write_json(action.output_book,book.to_dict())
            basis=export_ruling_basis(book)
            if action.output_basis is not None:
                write_json(action.output_basis,basis)
            if action.output_book is None and action.output_basis is None:
                print(json.dumps({'book':book.to_dict(),'basis':basis},
                                 ensure_ascii=False,allow_nan=False,indent=2))
        except (ValueError,OSError,ArithmeticError) as failure:
            parser.error(str(failure))
    else:
        try:
            limits=seating(action.capacity,action.strategy)
            if action.input is not None:
                batch=open_fixture(action.input)
                result=execute(batch['records'],*limits,as_of=batch.get('as_of',96))
            else:
                result=CACHE(*limits)
            text=json.dumps(result,ensure_ascii=False,allow_nan=False,indent=2)+'\n'
            if action.output is not None:
                action.output.write_text(text,encoding='utf-8')
            else:
                print(text,end='')
        except (ValueError,OSError) as failure:
            parser.error(str(failure))


if __name__=='__main__':
    main()
