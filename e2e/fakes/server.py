"""Фейки внешних сервисов для стенда E2E: Bot API Telegram и API платёжных провайдеров.

Работает внутри контейнера `fakes` (образ бота, только aiohttp из его зависимостей):

* ``:8081`` — Bot API (``/bot<token>/<method>``) + журнал вызовов ``/_e2e/tg/*``;
* ``:8082`` — http-API провайдеров (Platega, Heleket, CryptoBot, Cashera) и
  управление их состоянием ``/_e2e/pay/*``;
* ``:443``  — https-API YooKassa (контейнер в сети стенда под именем
  ``api.yookassa.ru``, сертификат выпущен тестовым CA стенда).

Состояние только в памяти: каждый прогон начинается с пустого стенда.
"""

from __future__ import annotations

import asyncio
import itertools
import json
import os
import ssl
import time
import uuid
from typing import Any

from aiohttp import web


BOT_USERNAME = os.environ.get('E2E_BOT_USERNAME', 'e2e_bedolaga_bot')

_seq = itertools.count(1)
_message_ids: dict[str, itertools.count] = {}
tg_calls: list[dict[str, Any]] = []
pay_requests: list[dict[str, Any]] = []

# Состояние платежей провайдеров: provider -> id -> объект.
pay_state: dict[str, dict[str, dict[str, Any]]] = {
    'yookassa': {},
    'yookassa_refunds': {},
    'platega': {},
    'heleket': {},
    'cryptobot': {},
    'cashera': {},
}
_cryptobot_invoice_ids = itertools.count(910_000)


def _now() -> int:
    return int(time.time())


def _maybe_json(value: str) -> Any:
    text = value.strip()
    if text[:1] in '{[':
        try:
            return json.loads(text)
        except ValueError:
            return value
    return value


async def _read_params(request: web.Request) -> dict[str, Any]:
    params: dict[str, Any] = {key: _maybe_json(value) for key, value in request.query.items()}
    content_type = request.content_type or ''
    if content_type == 'application/json':
        try:
            body = await request.json()
        except ValueError:
            body = {}
        if isinstance(body, dict):
            params.update(body)
        return params
    if request.can_read_body:
        form = await request.post()
        for key, value in form.items():
            if isinstance(value, web.FileField):
                params[key] = {'__file__': value.filename, 'content_type': value.content_type}
            else:
                params[key] = _maybe_json(str(value))
    return params


# ---------------------------------------------------------------- Telegram ---


def _bot_user(token: str) -> dict[str, Any]:
    bot_id = int(token.split(':', 1)[0]) if token.split(':', 1)[0].isdigit() else 1
    return {
        'id': bot_id,
        'is_bot': True,
        'first_name': 'E2E Bot',
        'username': BOT_USERNAME,
        'can_join_groups': False,
        'can_read_all_group_messages': False,
        'supports_inline_queries': False,
    }


def _chat(chat_id: Any) -> dict[str, Any]:
    try:
        numeric = int(chat_id)
    except (TypeError, ValueError):
        numeric = -1009999999999
    return {'id': numeric, 'type': 'private' if numeric > 0 else 'supergroup', 'title': None}


def _next_message_id(chat_id: Any) -> int:
    counter = _message_ids.setdefault(str(chat_id), itertools.count(1000))
    return next(counter)


def _message(token: str, params: dict[str, Any], *, message_id: int | None = None) -> dict[str, Any]:
    chat_id = params.get('chat_id')
    chat = {key: value for key, value in _chat(chat_id).items() if value is not None}
    message: dict[str, Any] = {
        'message_id': message_id if message_id is not None else _next_message_id(chat_id),
        'date': _now(),
        'chat': chat,
        'from': _bot_user(token),
    }
    if 'text' in params:
        message['text'] = str(params['text'])
    if 'caption' in params:
        message['caption'] = str(params['caption'])
    if isinstance(params.get('photo'), (str, dict)):
        message['photo'] = [{'file_id': 'e2e-photo', 'file_unique_id': 'e2e-photo-u', 'width': 1, 'height': 1}]
    if isinstance(params.get('document'), (str, dict)):
        message['document'] = {'file_id': 'e2e-doc', 'file_unique_id': 'e2e-doc-u'}
    markup = params.get('reply_markup')
    if isinstance(markup, dict) and 'inline_keyboard' in markup:
        message['reply_markup'] = markup
    return message


SEND_METHODS = {
    'sendmessage',
    'sendphoto',
    'senddocument',
    'sendvideo',
    'sendanimation',
    'sendaudio',
    'sendvoice',
    'sendsticker',
    'sendinvoice',
    'sendlocation',
    'senddice',
}
EDIT_METHODS = {'editmessagetext', 'editmessagecaption', 'editmessagemedia', 'editmessagereplymarkup'}


def _tg_result(token: str, method: str, params: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    name = method.lower()
    if name == 'getme':
        return 200, {'ok': True, 'result': _bot_user(token)}
    if name in SEND_METHODS:
        return 200, {'ok': True, 'result': _message(token, params)}
    if name in EDIT_METHODS:
        if params.get('inline_message_id'):
            return 200, {'ok': True, 'result': True}
        return 200, {'ok': True, 'result': _message(token, params, message_id=int(params.get('message_id') or 1))}
    if name == 'copymessage':
        return 200, {'ok': True, 'result': {'message_id': _next_message_id(params.get('chat_id'))}}
    if name == 'sendmediagroup':
        return 200, {'ok': True, 'result': [_message(token, params)]}
    if name == 'getchatmember':
        user_id = int(params.get('user_id') or 0)
        return 200, {
            'ok': True,
            'result': {'status': 'member', 'user': {'id': user_id, 'is_bot': False, 'first_name': 'E2E'}},
        }
    if name == 'getchat':
        return 200, {
            'ok': True,
            'result': {
                **{k: v for k, v in _chat(params.get('chat_id')).items() if v is not None},
                'accent_color_id': 0,
                'max_reaction_count': 11,
                'accepted_gift_types': {
                    'unlimited_gifts': False,
                    'limited_gifts': False,
                    'unique_gifts': False,
                    'premium_subscription': False,
                    'gifts_from_channels': False,
                },
            },
        }
    if name == 'getuserprofilephotos':
        return 200, {'ok': True, 'result': {'total_count': 0, 'photos': []}}
    if name == 'getmycommands':
        return 200, {'ok': True, 'result': []}
    if name == 'getwebhookinfo':
        return 200, {'ok': True, 'result': {'url': '', 'has_custom_certificate': False, 'pending_update_count': 0}}
    if name == 'createinvoicelink':
        return 200, {'ok': True, 'result': 'https://t.me/$e2e-invoice'}
    if name == 'getfile':
        return 200, {
            'ok': True,
            'result': {'file_id': str(params.get('file_id')), 'file_unique_id': 'e2e', 'file_path': 'e2e/file.bin'},
        }
    if name == 'getupdates':
        return 200, {'ok': True, 'result': []}
    if name == 'sendrichmessage':
        # Нестандартный метод: отвечаем «нет такого метода», бот откатывается на sendMessage.
        return 404, {'ok': False, 'error_code': 404, 'description': 'Not Found: method not found'}
    return 200, {'ok': True, 'result': True}


async def tg_method(request: web.Request) -> web.Response:
    token = request.match_info['token']
    method = request.match_info['method']
    params = await _read_params(request)
    status, payload = _tg_result(token, method, params)
    tg_calls.append(
        {
            'seq': next(_seq),
            'ts': time.time(),
            'method': method,
            'chat_id': params.get('chat_id'),
            'params': params,
            'result': payload.get('result'),
        }
    )
    return web.json_response(payload, status=status)


async def tg_calls_view(request: web.Request) -> web.Response:
    after = int(request.query.get('after_seq', '0') or 0)
    chat_id = request.query.get('chat_id')
    method = request.query.get('method')
    items = [
        call
        for call in tg_calls
        if call['seq'] > after
        and (chat_id is None or str(call['chat_id']) == chat_id)
        and (method is None or call['method'].lower() == method.lower())
    ]
    return web.json_response({'calls': items, 'last_seq': tg_calls[-1]['seq'] if tg_calls else 0})


async def health(_: web.Request) -> web.Response:
    return web.json_response({'ok': True})


# ---------------------------------------------------------------- Providers ---


def _record(provider: str, request: web.Request, body: Any, response: Any) -> None:
    pay_requests.append(
        {
            'seq': next(_seq),
            'ts': time.time(),
            'provider': provider,
            'method': request.method,
            'path': request.path,
            'headers': {k: v for k, v in request.headers.items() if k.lower() != 'authorization'},
            'body': body,
            'response': response,
        }
    )


def _json(payload: Any, status: int = 200) -> web.Response:
    # Heleket и CryptoBot проверяют Content-Type строго: без charset.
    return web.Response(body=json.dumps(payload), status=status, headers={'Content-Type': 'application/json'})


async def _body(request: web.Request) -> Any:
    raw = await request.read()
    if not raw:
        return {}
    try:
        return json.loads(raw)
    except ValueError:
        return raw.decode('utf-8', 'replace')


# Platega ---------------------------------------------------------------------


async def platega_create(request: web.Request) -> web.Response:
    body = await _body(request)
    transaction_id = str(uuid.uuid4())
    amount = (body.get('paymentDetails') or {}).get('amount') if isinstance(body, dict) else None
    state = {
        'transactionId': transaction_id,
        'status': 'PENDING',
        'payload': body.get('payload') if isinstance(body, dict) else None,
        'amount': amount,
    }
    pay_state['platega'][transaction_id] = state
    response = {
        'transactionId': transaction_id,
        'status': 'PENDING',
        'redirect': f'https://pay.e2e.invalid/platega/{transaction_id}',
        'expiresIn': '00:30:00',
        'paymentMethod': body.get('paymentMethod') if isinstance(body, dict) else None,
    }
    _record('platega', request, body, response)
    return _json(response)


async def platega_status(request: web.Request) -> web.Response:
    transaction_id = request.match_info['tid']
    state = pay_state['platega'].get(transaction_id)
    if state is None:
        return _json({'message': 'not found'}, status=404)
    return _json({'id': transaction_id, **state})


# Heleket ---------------------------------------------------------------------


async def heleket_create(request: web.Request) -> web.Response:
    body = await _body(request)
    payment_uuid = str(uuid.uuid4())
    order_id = body.get('order_id') if isinstance(body, dict) else None
    result = {
        'uuid': payment_uuid,
        'order_id': order_id,
        'amount': body.get('amount') if isinstance(body, dict) else None,
        'currency': body.get('currency') if isinstance(body, dict) else None,
        'payer_currency': body.get('to_currency') if isinstance(body, dict) else None,
        'url': f'https://pay.e2e.invalid/heleket/{payment_uuid}',
        'status': 'check',
        'payment_status': 'check',
        'is_final': False,
        'expired_at': _now() + 3600,
    }
    pay_state['heleket'][payment_uuid] = result
    response = {'state': 0, 'result': result}
    _record('heleket', request, body, response)
    return _json(response)


async def heleket_info(request: web.Request) -> web.Response:
    body = await _body(request)
    wanted = body.get('uuid') if isinstance(body, dict) else None
    order_id = body.get('order_id') if isinstance(body, dict) else None
    for item in pay_state['heleket'].values():
        if item['uuid'] == wanted or (order_id and item['order_id'] == order_id):
            return _json({'state': 0, 'result': item})
    return _json({'state': 1, 'message': 'not found'}, status=404)


# CryptoBot -------------------------------------------------------------------


async def cryptobot_api(request: web.Request) -> web.Response:
    endpoint = request.match_info['endpoint']
    body = await _body(request) if request.method == 'POST' else dict(request.query)
    if endpoint == 'createInvoice':
        invoice_id = next(_cryptobot_invoice_ids)
        result = {
            'invoice_id': invoice_id,
            'hash': uuid.uuid4().hex,
            'currency_type': 'crypto',
            'asset': body.get('asset', 'USDT'),
            'amount': str(body.get('amount')),
            'status': 'active',
            'created_at': '2026-01-01T00:00:00.000Z',
            'bot_invoice_url': f'https://t.me/CryptoBot?start=e2e{invoice_id}',
            'mini_app_invoice_url': f'https://t.me/CryptoBot/app?startapp=e2e{invoice_id}',
            'web_app_invoice_url': f'https://app.send.tg/invoices/e2e{invoice_id}',
            'payload': body.get('payload'),
        }
        pay_state['cryptobot'][str(invoice_id)] = result
        response = {'ok': True, 'result': result}
    elif endpoint == 'getInvoices':
        response = {'ok': True, 'result': {'items': list(pay_state['cryptobot'].values())}}
    elif endpoint == 'getMe':
        response = {'ok': True, 'result': {'app_id': 1, 'name': 'e2e', 'payment_processing_bot_username': 'CryptoBot'}}
    elif endpoint == 'getExchangeRates':
        response = {'ok': True, 'result': []}
    else:
        response = {'ok': True, 'result': []}
    _record('cryptobot', request, body, response)
    return _json(response)


# Cashera ---------------------------------------------------------------------


async def cashera_create(request: web.Request) -> web.Response:
    body = await _body(request)
    transaction_uuid = str(uuid.uuid4())
    transaction = {
        'uuid': transaction_uuid,
        'external_id': body.get('external_id'),
        'status': 'pending',
        'amount': body.get('amount'),
        'currency': body.get('currency', 'RUB'),
        'payment_method': body.get('payment_method'),
        'payment_url': f'https://pay.e2e.invalid/cashera/{transaction_uuid}',
        'expires_at': '2099-01-01T00:00:00Z',
    }
    pay_state['cashera'][transaction_uuid] = transaction
    _record('cashera', request, body, transaction)
    return _json(transaction, status=201)


async def cashera_get(request: web.Request) -> web.Response:
    transaction_uuid = request.match_info['tid']
    if transaction_uuid in pay_state['cashera']:
        return _json(pay_state['cashera'][transaction_uuid])
    return _json({'message': 'not found'}, status=404)


async def cashera_by_external(request: web.Request) -> web.Response:
    external_id = request.match_info['eid']
    for item in pay_state['cashera'].values():
        if item['external_id'] == external_id:
            return _json(item)
    return _json({'message': 'not found'}, status=404)


async def cashera_h2h(request: web.Request) -> web.Response:
    transaction_uuid = request.match_info['tid']
    item = pay_state['cashera'].get(transaction_uuid)
    if item is None:
        return _json({'message': 'not found'}, status=404)
    return _json({'amount': item['amount'], 'qr': item['payment_url']})


# YooKassa (https, api.yookassa.ru) ---------------------------------------------


def _yk_amount(value: Any) -> dict[str, str]:
    if isinstance(value, dict):
        return {'value': str(value.get('value')), 'currency': str(value.get('currency', 'RUB'))}
    return {'value': str(value), 'currency': 'RUB'}


async def yookassa_create_payment(request: web.Request) -> web.Response:
    body = await _body(request)
    payment_id = f'2e2e{uuid.uuid4().hex[:4]}-000f-5000-9000-{uuid.uuid4().hex[:12]}'
    payment = {
        'id': payment_id,
        'status': 'pending',
        'paid': False,
        'amount': _yk_amount(body.get('amount')),
        'description': body.get('description'),
        'metadata': body.get('metadata') or {},
        'recipient': {'account_id': 'e2e', 'gateway_id': 'e2e'},
        'created_at': '2026-01-01T00:00:00.000Z',
        'confirmation': {
            'type': 'redirect',
            'confirmation_url': f'https://yoomoney.e2e.invalid/checkout/{payment_id}',
        },
        'test': False,
        'refundable': False,
    }
    pay_state['yookassa'][payment_id] = payment
    _record('yookassa', request, body, payment)
    return _json(payment)


async def yookassa_get_payment(request: web.Request) -> web.Response:
    payment = pay_state['yookassa'].get(request.match_info['pid'])
    if payment is None:
        return _json({'type': 'error', 'code': 'not_found', 'description': 'Payment not found'}, status=404)
    return _json(payment)


async def yookassa_get_refund(request: web.Request) -> web.Response:
    refund = pay_state['yookassa_refunds'].get(request.match_info['rid'])
    if refund is None:
        return _json({'type': 'error', 'code': 'not_found', 'description': 'Refund not found'}, status=404)
    return _json(refund)


# Управление (тесты) -------------------------------------------------------------


async def ctl_requests(request: web.Request) -> web.Response:
    provider = request.query.get('provider')
    after = int(request.query.get('after_seq', '0') or 0)
    items = [r for r in pay_requests if r['seq'] > after and (provider is None or r['provider'] == provider)]
    return web.json_response({'requests': items})


async def ctl_state(request: web.Request) -> web.Response:
    provider = request.match_info['provider']
    return web.json_response(pay_state.get(provider, {}))


async def ctl_yookassa_succeed(request: web.Request) -> web.Response:
    payment = pay_state['yookassa'].get(request.match_info['pid'])
    if payment is None:
        return web.json_response({'error': 'not found'}, status=404)
    patch = await _body(request)
    payment.update(
        {
            'status': 'succeeded',
            'paid': True,
            'refundable': True,
            'captured_at': '2026-01-01T00:00:05.000Z',
            'income_amount': payment['amount'],
            'payment_method': {'type': 'bank_card', 'id': payment['id'], 'saved': False, 'title': 'Bank card *4242'},
        }
    )
    if isinstance(patch, dict):
        payment.update(patch)
    return web.json_response(payment)


async def ctl_yookassa_refund(request: web.Request) -> web.Response:
    body = await _body(request)
    payment = pay_state['yookassa'].get(body.get('payment_id'))
    if payment is None:
        return web.json_response({'error': 'payment not found'}, status=404)
    refund_id = f'2e2e{uuid.uuid4().hex[:4]}-0015-5000-8000-{uuid.uuid4().hex[:12]}'
    refund = {
        'id': refund_id,
        'payment_id': payment['id'],
        'status': body.get('status', 'succeeded'),
        'amount': _yk_amount(body.get('amount') or payment['amount']),
        'created_at': '2026-01-01T00:01:00.000Z',
    }
    pay_state['yookassa_refunds'][refund_id] = refund
    return web.json_response(refund)


async def ctl_set_status(request: web.Request) -> web.Response:
    provider = request.match_info['provider']
    item_id = request.match_info['item']
    body = await _body(request)
    item = pay_state.get(provider, {}).get(item_id)
    if item is None:
        return web.json_response({'error': 'not found'}, status=404)
    if isinstance(body, dict):
        item.update(body)
    return web.json_response(item)


async def ctl_reset(_: web.Request) -> web.Response:
    tg_calls.clear()
    pay_requests.clear()
    for bucket in pay_state.values():
        bucket.clear()
    return web.json_response({'ok': True})


def tg_app() -> web.Application:
    app = web.Application(client_max_size=50 * 1024 * 1024)
    app.router.add_get('/_e2e/health', health)
    app.router.add_get('/_e2e/tg/calls', tg_calls_view)
    app.router.add_post('/_e2e/reset', ctl_reset)
    app.router.add_route('*', '/bot{token}/{method}', tg_method)
    return app


def pay_app() -> web.Application:
    app = web.Application()
    app.router.add_get('/_e2e/health', health)
    app.router.add_get('/_e2e/pay/requests', ctl_requests)
    app.router.add_get('/_e2e/pay/state/{provider}', ctl_state)
    app.router.add_post('/_e2e/pay/yookassa/{pid}/succeed', ctl_yookassa_succeed)
    app.router.add_post('/_e2e/pay/yookassa-refund', ctl_yookassa_refund)
    app.router.add_post('/_e2e/pay/{provider}/{item}', ctl_set_status)
    app.router.add_post('/_e2e/reset', ctl_reset)
    # Platega (PLATEGA_BASE_URL=http://fakes:8082/platega)
    app.router.add_post('/platega/transaction/process', platega_create)
    app.router.add_post('/platega/v2/transaction/process', platega_create)
    app.router.add_get('/platega/transaction/{tid}', platega_status)
    # Heleket (HELEKET_BASE_URL=http://fakes:8082/heleket/v1)
    app.router.add_post('/heleket/v1/payment', heleket_create)
    app.router.add_post('/heleket/v1/payment/info', heleket_info)
    # CryptoBot (CRYPTOBOT_BASE_URL=http://fakes:8082/cryptobot)
    app.router.add_route('*', '/cryptobot/api/{endpoint}', cryptobot_api)
    # Cashera (CASHERA_BASE_URL=http://fakes:8082/cashera/api/v1)
    app.router.add_post('/cashera/api/v1/integration/transactions', cashera_create)
    app.router.add_get('/cashera/api/v1/integration/transactions/by-external-id/{eid}', cashera_by_external)
    app.router.add_get('/cashera/api/v1/integration/transactions/{tid}/h2h', cashera_h2h)
    app.router.add_get('/cashera/api/v1/integration/transactions/{tid}', cashera_get)
    return app


def yookassa_app() -> web.Application:
    app = web.Application()
    app.router.add_post('/v3/payments', yookassa_create_payment)
    app.router.add_get('/v3/payments/{pid}', yookassa_get_payment)
    app.router.add_get('/v3/refunds/{rid}', yookassa_get_refund)
    return app


def _tls_context() -> ssl.SSLContext | None:
    cert, key = os.environ.get('E2E_TLS_CERT'), os.environ.get('E2E_TLS_KEY')
    if not cert or not os.path.exists(cert):
        return None
    context = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    context.load_cert_chain(cert, key)
    return context


async def main() -> None:
    runners = []
    for app, port, tls in ((tg_app(), 8081, False), (pay_app(), 8082, False), (yookassa_app(), 443, True)):
        runner = web.AppRunner(app, access_log=None)
        await runner.setup()
        ssl_context = _tls_context() if tls else None
        if tls and ssl_context is None:
            continue
        site = web.TCPSite(runner, '0.0.0.0', port, ssl_context=ssl_context)
        await site.start()
        runners.append(runner)
    print('e2e fakes are up', flush=True)
    await asyncio.Event().wait()


if __name__ == '__main__':
    asyncio.run(main())
