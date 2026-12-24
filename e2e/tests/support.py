"""Клиенты стенда E2E: кабинет, панель Remnawave, БД бота, фейковый Telegram и провайдеры.

Всё синхронное: сценарии читаются как пошаговые инструкции, а БД бота опрашивается
коротким `asyncio.run` на каждый запрос (стенд маленький, скорость не важна).
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import itertools
import json
import secrets
import time
import urllib.parse
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import asyncpg
import httpx


PANEL_PROXY_HEADERS = {'X-Forwarded-Proto': 'https', 'X-Forwarded-For': '127.0.0.1'}
GIB = 1024**3
_ip_counter = itertools.count(1)
_tg_counter = itertools.count(1)


def unique_ip() -> str:
    """Свой «клиентский» IP для каждого пользователя: rate limit кабинета считается по IP."""
    n = next(_ip_counter) + secrets.randbelow(200) * 256
    return f'10.{77 + (n >> 16) % 100}.{(n >> 8) % 256}.{n % 256 or 1}'


def unique_telegram_id() -> int:
    return 5_100_000_000 + secrets.randbelow(10**8) * 10 + next(_tg_counter) % 10


def unique_email(prefix: str = 'e2e') -> str:
    return f'{prefix}-{uuid.uuid4().hex[:12]}@example.com'


def wait_until(probe: Callable[[], Any], *, timeout: float = 30.0, interval: float = 0.5, what: str = 'условие') -> Any:
    """Повторяет `probe`, пока он не вернёт truthy; иначе падает с последним значением."""
    deadline = time.monotonic() + timeout
    last: Any = None
    while True:
        last = probe()
        if last:
            return last
        if time.monotonic() > deadline:
            raise AssertionError(f'не дождались: {what} (последнее значение: {last!r})')
        time.sleep(interval)


def expect(response: httpx.Response, *statuses: int) -> Any:
    wanted = statuses or (200,)
    if response.status_code not in wanted:
        raise AssertionError(
            f'{response.request.method} {response.request.url.path} → {response.status_code}, ждали {wanted}: '
            f'{response.text[:2000]}'
        )
    if not response.content:
        return None
    try:
        return response.json()
    except ValueError:
        return response.text


# ---------------------------------------------------------------------- DB ---


class Db:
    def __init__(self, dsn: str) -> None:
        self.dsn = dsn

    async def _call(self, op: str, sql: str, args: tuple[Any, ...]) -> Any:
        conn = await asyncpg.connect(self.dsn)
        try:
            return await getattr(conn, op)(sql, *args)
        finally:
            await conn.close()

    def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        return [dict(r) for r in asyncio.run(self._call('fetch', sql, args))]

    def fetchrow(self, sql: str, *args: Any) -> dict[str, Any] | None:
        row = asyncio.run(self._call('fetchrow', sql, args))
        return dict(row) if row is not None else None

    def fetchval(self, sql: str, *args: Any) -> Any:
        return asyncio.run(self._call('fetchval', sql, args))

    def execute(self, sql: str, *args: Any) -> str:
        return asyncio.run(self._call('execute', sql, args))

    # Частые запросы сценариев.
    def user(self, user_id: int) -> dict[str, Any]:
        row = self.fetchrow('SELECT * FROM users WHERE id = $1', user_id)
        assert row is not None, f'пользователь {user_id} не найден в БД'
        return row

    def user_by_telegram(self, telegram_id: int) -> dict[str, Any] | None:
        return self.fetchrow('SELECT * FROM users WHERE telegram_id = $1', telegram_id)

    def balance(self, user_id: int) -> int:
        return int(self.fetchval('SELECT balance_kopeks FROM users WHERE id = $1', user_id))

    def subscriptions(self, user_id: int) -> list[dict[str, Any]]:
        return self.fetch('SELECT * FROM subscriptions WHERE user_id = $1 ORDER BY id', user_id)

    def transactions(self, user_id: int, type_: str | None = None) -> list[dict[str, Any]]:
        if type_:
            return self.fetch('SELECT * FROM transactions WHERE user_id = $1 AND type = $2 ORDER BY id', user_id, type_)
        return self.fetch('SELECT * FROM transactions WHERE user_id = $1 ORDER BY id', user_id)


# ------------------------------------------------------------------- panel ---


class Panel:
    def __init__(self, base_url: str, token: str) -> None:
        self.http = httpx.Client(
            base_url=base_url,
            headers={**PANEL_PROXY_HEADERS, 'Authorization': f'Bearer {token}'},
            timeout=30,
        )

    def user(self, panel_id: int) -> dict[str, Any]:
        return expect(self.http.get(f'/api/users/{panel_id}'))['response']

    def user_of(self, subscription: dict[str, Any]) -> dict[str, Any]:
        """Пользователь панели, привязанный к строке `subscriptions` бота."""
        if subscription.get('remnawave_id'):
            return self.user(int(subscription['remnawave_id']))
        short = subscription.get('remnawave_short_uuid')
        assert short, f'подписка {subscription.get("id")} не привязана к пользователю панели'
        return expect(self.http.get(f'/api/users/by-short-uuid/{short}'))['response']

    def users_by_telegram_id(self, telegram_id: int) -> list[dict[str, Any]]:
        response = self.http.get(f'/api/users/by-telegram-id/{telegram_id}')
        if response.status_code == 404:
            return []
        return expect(response)['response']

    def users_by_email(self, email: str) -> list[dict[str, Any]]:
        response = self.http.get(f'/api/users/by-email/{email}')
        if response.status_code == 404:
            return []
        return expect(response)['response']

    def internal_squads(self) -> list[dict[str, Any]]:
        return expect(self.http.get('/api/internal-squads'))['response']['internalSquads']

    @staticmethod
    def used_bytes(user: dict[str, Any]) -> int:
        traffic = user.get('userTraffic') or {}
        return int(traffic.get('usedTrafficBytes', user.get('usedTrafficBytes', 0)) or 0)


# ----------------------------------------------------------------- cabinet ---


@dataclass
class CabinetUser:
    id: int
    email: str | None
    password: str | None
    telegram_id: int | None
    referral_code: str
    access_token: str
    refresh_token: str
    ip: str


class Cabinet:
    """HTTP-клиент API кабинета (`/cabinet/...`) от имени одного пользователя."""

    def __init__(self, stand: Stand, *, ip: str | None = None) -> None:
        self.stand = stand
        self.ip = ip or unique_ip()
        self.http = httpx.Client(
            base_url=f'{stand.urls["bot"]}/cabinet',
            headers={'X-Forwarded-For': self.ip},
            timeout=90,
        )
        self.user: CabinetUser | None = None

    # --- auth ---
    def _adopt(self, data: dict[str, Any], *, email: str | None, password: str | None) -> CabinetUser:
        self.http.headers['Authorization'] = f'Bearer {data["access_token"]}'
        user = data['user']
        self.user = CabinetUser(
            id=user['id'],
            email=email,
            password=password,
            telegram_id=user.get('telegram_id'),
            referral_code=user.get('referral_code') or '',
            access_token=data['access_token'],
            refresh_token=data['refresh_token'],
            ip=self.ip,
        )
        return self.user

    def register_email(self, *, email: str | None = None, referral_code: str | None = None) -> CabinetUser:
        email = email or unique_email()
        password = secrets.token_urlsafe(12)
        body = {
            'email': email,
            'password': password,
            'first_name': 'E2E',
            'language': 'ru',
            'referral_code': referral_code,
        }
        expect(self.http.post('/auth/email/register/standalone', json=body), 200, 201)
        return self.login_email(email, password)

    def login_email(self, email: str, password: str) -> CabinetUser:
        data = expect(self.http.post('/auth/email/login', json={'email': email, 'password': password}))
        return self._adopt(data, email=email, password=password)

    def login_telegram(
        self,
        telegram_id: int,
        *,
        first_name: str = 'E2E',
        username: str | None = None,
        referral_code: str | None = None,
    ) -> CabinetUser:
        init_data = self.stand.telegram_init_data(telegram_id, first_name=first_name, username=username)
        body = {'init_data': init_data, 'referral_code': referral_code}
        data = expect(self.http.post('/auth/telegram', json=body))
        return self._adopt(data, email=None, password=None)

    # --- shortcuts ---
    def get(self, path: str, **kwargs: Any) -> httpx.Response:
        return self.http.get(path, **kwargs)

    def post(self, path: str, body: Any = None, **kwargs: Any) -> httpx.Response:
        return self.http.post(path, json=body, **kwargs)

    def put(self, path: str, body: Any = None, **kwargs: Any) -> httpx.Response:
        return self.http.put(path, json=body, **kwargs)

    def subscription(self) -> dict[str, Any]:
        return expect(self.get('/subscription'))

    def balance(self) -> int:
        return int(expect(self.get('/balance'))['balance_kopeks'])

    def topup(self, method: str, amount_kopeks: int, option: str | None = None) -> dict[str, Any]:
        body = {'amount_kopeks': amount_kopeks, 'payment_method': method, 'payment_option': option}
        return expect(self.post('/balance/topup', body))


# -------------------------------------------------------------- Telegram ---


@dataclass
class TgUser:
    id: int = field(default_factory=unique_telegram_id)
    first_name: str = 'E2E'
    username: str | None = None
    language_code: str = 'ru'

    def as_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            'id': self.id,
            'is_bot': False,
            'first_name': self.first_name,
            'language_code': self.language_code,
        }
        if self.username:
            data['username'] = self.username
        return data


class FakeTelegram:
    """Журнал фейкового Bot API + отправка апдейтов боту через его вебхук."""

    _update_ids = itertools.count(int(time.time()) % 10**6 * 1000)

    def __init__(self, stand: Stand) -> None:
        self.stand = stand
        self.http = httpx.Client(timeout=30)

    def calls(self, *, chat_id: int | None = None, method: str | None = None, after: int = 0) -> list[dict[str, Any]]:
        params: dict[str, Any] = {'after_seq': after}
        if chat_id is not None:
            params['chat_id'] = chat_id
        if method:
            params['method'] = method
        return expect(self.http.get(f'{self.stand.urls["fakes_tg"]}/_e2e/tg/calls', params=params))['calls']

    def last_seq(self) -> int:
        return expect(self.http.get(f'{self.stand.urls["fakes_tg"]}/_e2e/tg/calls', params={'after_seq': 10**12}))[
            'last_seq'
        ]

    def send_update(self, update: dict[str, Any]) -> None:
        update = {'update_id': next(self._update_ids), **update}
        response = self.http.post(
            f'{self.stand.urls["bot"]}/webhook',
            json=update,
            headers={'X-Telegram-Bot-Api-Secret-Token': self.stand.secrets['webhook_secret']},
        )
        expect(response)


SHOWN_METHODS = {'sendMessage', 'editMessageText', 'sendPhoto', 'editMessageMedia', 'editMessageCaption'}


class BotChat:
    """Диалог одного Telegram-пользователя с ботом через фейковый Bot API."""

    def __init__(self, stand: Stand, user: TgUser | None = None) -> None:
        self.stand = stand
        self.tg = stand.tg
        self.user = user or TgUser()
        self.screen: dict[str, Any] | None = None  # последний показанный экран (вызов Bot API)
        self._last_sent = 0.0

    def _throttle(self) -> None:
        # Бот молча отбрасывает апдейты одного пользователя чаще раза в 0.5 с.
        delay = 0.8 - (time.monotonic() - self._last_sent)
        if delay > 0:
            time.sleep(delay)
        self._last_sent = time.monotonic()

    def _chat(self) -> dict[str, Any]:
        return {'id': self.user.id, 'type': 'private', 'first_name': self.user.first_name}

    def wait_screen(
        self,
        after: int,
        *,
        timeout: float = 30.0,
        contains: str | None = None,
        button: str | None = None,
    ) -> dict[str, Any]:
        def probe() -> dict[str, Any] | None:
            for call in reversed(self.tg.calls(chat_id=self.user.id, after=after)):
                if call['method'] not in SHOWN_METHODS:
                    continue
                if contains and contains not in self.text_of(call):
                    continue
                if button and not any((b.get('callback_data') or '').startswith(button) for b in self.buttons_of(call)):
                    continue
                return call
            return None

        call = wait_until(
            probe, timeout=timeout, what=f'ответ бота пользователю {self.user.id} ({contains or "любой"})'
        )
        self.screen = call
        return call

    def send_text(
        self, text: str, *, wait: bool = True, contains: str | None = None, button: str | None = None
    ) -> dict[str, Any] | None:
        self._throttle()
        after = self.tg.last_seq()
        message: dict[str, Any] = {
            'message_id': next(FakeTelegram._update_ids) % 10**6,
            'date': int(time.time()),
            'chat': self._chat(),
            'from': self.user.as_dict(),
            'text': text,
        }
        if text.startswith('/'):
            command = text.split(maxsplit=1)[0]
            message['entities'] = [{'type': 'bot_command', 'offset': 0, 'length': len(command)}]
        self.tg.send_update({'message': message})
        return self.wait_screen(after, contains=contains, button=button) if wait else None

    def press(
        self, callback_data: str, *, contains: str | None = None, button: str | None = None, timeout: float = 30.0
    ) -> dict[str, Any]:
        assert self.screen is not None, 'нет экрана, на котором нажимать кнопку'
        self._throttle()
        after = self.tg.last_seq()
        result = self.screen.get('result') or {}
        self.tg.send_update(
            {
                'callback_query': {
                    'id': str(uuid.uuid4().int)[:18],
                    'from': self.user.as_dict(),
                    'chat_instance': str(self.user.id),
                    'data': callback_data,
                    'message': {
                        'message_id': result.get('message_id', 1),
                        'date': int(time.time()),
                        'chat': self._chat(),
                        'from': {
                            'id': int(self.stand.secrets['bot_token'].split(':')[0]),
                            'is_bot': True,
                            'first_name': 'E2E Bot',
                        },
                        'text': self.text_of(self.screen) or '.',
                    },
                }
            }
        )
        return self.wait_screen(after, contains=contains, button=button, timeout=timeout)

    @staticmethod
    def text_of(call: dict[str, Any]) -> str:
        params = call.get('params') or {}
        return str(params.get('text') or params.get('caption') or '')

    @staticmethod
    def buttons_of(call: dict[str, Any]) -> list[dict[str, Any]]:
        markup = (call.get('params') or {}).get('reply_markup') or {}
        if not isinstance(markup, dict):
            return []
        return [button for row in markup.get('inline_keyboard') or [] for button in row]

    def buttons(self) -> list[dict[str, Any]]:
        assert self.screen is not None
        return self.buttons_of(self.screen)

    def button(self, prefix: str) -> str:
        for button in self.buttons():
            data = button.get('callback_data') or ''
            if data == prefix or data.startswith(prefix):
                return data
        raise AssertionError(
            f'кнопки {prefix!r} нет на экране; есть: {[b.get("callback_data") or b.get("url") for b in self.buttons()]}'
        )


# ------------------------------------------------------------- providers ---


class Providers:
    """Фейковые API провайдеров (состояние) и подписанные вебхуки в бота."""

    def __init__(self, stand: Stand) -> None:
        self.stand = stand
        self.http = httpx.Client(timeout=60)
        self.s = stand.secrets

    # --- состояние фейков ---
    def requests(self, provider: str) -> list[dict[str, Any]]:
        url = f'{self.stand.urls["fakes_pay"]}/_e2e/pay/requests'
        return expect(self.http.get(url, params={'provider': provider}))['requests']

    def state(self, provider: str) -> dict[str, Any]:
        return expect(self.http.get(f'{self.stand.urls["fakes_pay"]}/_e2e/pay/state/{provider}'))

    def _webhook(self, path: str, *, content: bytes, headers: dict[str, str]) -> httpx.Response:
        return self.http.post(
            f'{self.stand.urls["bot"]}{path}',
            content=content,
            headers={'Content-Type': 'application/json', **headers},
        )

    # --- YooKassa: не подписывает вебхуки; бот перепроверяет платёж в API (фейк по https) ---
    def yookassa_succeed(self, payment_id: str) -> None:
        expect(self.http.post(f'{self.stand.urls["fakes_pay"]}/_e2e/pay/yookassa/{payment_id}/succeed', json={}))

    def yookassa_refund(self, payment_id: str, amount_rub: str | None = None) -> str:
        body: dict[str, Any] = {'payment_id': payment_id}
        if amount_rub:
            body['amount'] = {'value': amount_rub, 'currency': 'RUB'}
        return expect(self.http.post(f'{self.stand.urls["fakes_pay"]}/_e2e/pay/yookassa-refund', json=body))['id']

    def yookassa_webhook(self, event: str, object_id: str, *, sender_ip: str = '185.71.76.1') -> httpx.Response:
        body = json.dumps({'type': 'notification', 'event': event, 'object': {'id': object_id}}).encode()
        return self._webhook('/yookassa-webhook', content=body, headers={'X-Forwarded-For': sender_ip})

    # --- Platega: статические заголовки X-MerchantId / X-Secret ---
    def platega_webhook(self, payload: dict[str, Any], *, secret: str | None = None) -> httpx.Response:
        headers = {'X-MerchantId': self.s['platega_merchant_id'], 'X-Secret': secret or self.s['platega_secret']}
        return self._webhook('/platega-webhook', content=json.dumps(payload).encode(), headers=headers)

    # --- Heleket: sign = md5(base64(json без sign) + api_key) ---
    def heleket_sign(self, payload: dict[str, Any], api_key: str | None = None) -> str:
        serialized = json.dumps(payload, ensure_ascii=False, separators=(',', ':')).replace('/', '\\/')
        encoded = base64.b64encode(serialized.encode('utf-8')).decode('utf-8')
        return hashlib.md5(f'{encoded}{api_key or self.s["heleket_api_key"]}'.encode()).hexdigest()

    def heleket_webhook(self, payload: dict[str, Any], *, api_key: str | None = None) -> httpx.Response:
        signed = {**payload, 'sign': self.heleket_sign(payload, api_key)}
        return self._webhook('/heleket-webhook', content=json.dumps(signed, ensure_ascii=False).encode(), headers={})

    # --- CryptoBot: HMAC-SHA256(key=sha256(token), body) ---
    def cryptobot_webhook(self, payload: dict[str, Any], *, token: str | None = None) -> httpx.Response:
        body = json.dumps(payload, separators=(',', ':')).encode()
        key = hashlib.sha256((token or self.s['cryptobot_api_token']).encode()).digest()
        signature = hmac.new(key, body, hashlib.sha256).hexdigest()
        return self._webhook('/cryptobot-webhook', content=body, headers={'Crypto-Pay-API-Signature': signature})

    # --- Cashera: статические X-Api-Key / X-Secret ---
    def cashera_webhook(self, payload: dict[str, Any], *, secret: str | None = None) -> httpx.Response:
        headers = {'X-Api-Key': self.s['cashera_api_key'], 'X-Secret': secret or self.s['cashera_api_secret']}
        return self._webhook('/cashera-webhook', content=json.dumps(payload).encode(), headers=headers)

    # --- Tribute: trbt-signature = HMAC-SHA256(api_key, body) ---
    def tribute_webhook(self, payload: dict[str, Any], *, api_key: str | None = None) -> httpx.Response:
        body = json.dumps(payload).encode()
        signature = hmac.new((api_key or self.s['tribute_api_key']).encode(), body, hashlib.sha256).hexdigest()
        return self._webhook('/tribute-webhook', content=body, headers={'trbt-signature': signature})


# ------------------------------------------------------- payment flows ---

PAYMENT_TABLES = {
    'yookassa': 'yookassa_payments',
    'platega': 'platega_payments',
    'heleket': 'heleket_payments',
    'cryptobot': 'cryptobot_payments',
    'cashera': 'cashera_payments',
}
TOPUP_OPTIONS = {'platega': '2', 'cashera': 'sbp'}


@dataclass
class Payment:
    """Пополнение через провайдера: инвойс создан кабинетом, исход шлём вебхуком."""

    stand: Stand
    provider: str
    user_id: int
    amount_kopeks: int
    row: dict[str, Any]
    topup: dict[str, Any]
    last_refund_id: str | None = None

    @property
    def external_id(self) -> str:
        """Ключ идемпотентности `transactions.external_id` для этого платежа."""
        return {
            'yookassa': lambda r: r['yookassa_payment_id'],
            'platega': lambda r: r['platega_transaction_id'] or r['correlation_id'],
            'heleket': lambda r: r['uuid'],
            'cryptobot': lambda r: r['invoice_id'],
            'cashera': lambda r: r['cashera_uuid'] or r['order_id'],
        }[self.provider](self.row)

    def refresh(self) -> dict[str, Any]:
        table = PAYMENT_TABLES[self.provider]
        self.row = self.stand.db.fetchrow(f'SELECT * FROM {table} WHERE id = $1', self.row['id'])
        return self.row

    def succeed(self) -> httpx.Response:
        p, r = self.stand.providers, self.row
        if self.provider == 'yookassa':
            p.yookassa_succeed(r['yookassa_payment_id'])
            return p.yookassa_webhook('payment.succeeded', r['yookassa_payment_id'])
        if self.provider == 'platega':
            return p.platega_webhook(
                {
                    'id': r['platega_transaction_id'],
                    'status': 'CONFIRMED',
                    'amount': self.amount_kopeks / 100,
                    'currency': 'RUB',
                    'payload': r['payload'],
                }
            )
        if self.provider == 'heleket':
            return p.heleket_webhook(
                {
                    'type': 'payment',
                    'uuid': r['uuid'],
                    'order_id': r['order_id'],
                    'amount': r['amount'],
                    'payment_amount': r['amount'],
                    'merchant_amount': r['amount'],
                    'currency': r['currency'],
                    'status': 'paid',
                    'is_final': True,
                }
            )
        if self.provider == 'cryptobot':
            return p.cryptobot_webhook(
                {
                    'update_id': secrets.randbelow(10**9),
                    'update_type': 'invoice_paid',
                    'request_date': '2026-01-01T00:00:00.000Z',
                    'payload': {
                        'invoice_id': int(r['invoice_id']),
                        'status': 'paid',
                        'asset': r['asset'],
                        'amount': r['amount'],
                        'paid_at': '2026-01-01T00:00:01.000Z',
                    },
                }
            )
        if self.provider == 'cashera':
            return p.cashera_webhook(self._cashera_event('paid'))
        raise AssertionError(self.provider)

    def _cashera_event(self, status: str) -> dict[str, Any]:
        return {
            'event': 'transaction.status_updated',
            'transaction': {
                'uuid': self.row['cashera_uuid'],
                'external_id': self.row['order_id'],
                'status': status,
                'amount': self.amount_kopeks,
                'gross_amount': self.amount_kopeks,
                'net_amount': self.amount_kopeks,
                'currency': 'RUB',
                'payment_method': self.row.get('payment_method') or 'sbp',
                'paid_at': '2026-01-01T00:00:01Z',
            },
        }

    def reverse(self, kind: str = 'refund') -> httpx.Response:
        """Возврат/чарджбэк от провайдера (где провайдер его присылает)."""
        p, r = self.stand.providers, self.row
        if self.provider == 'yookassa':
            if not (kind == 'repeat' and self.last_refund_id):
                self.last_refund_id = p.yookassa_refund(r['yookassa_payment_id'])
            return p.yookassa_webhook('refund.succeeded', self.last_refund_id)
        if self.provider == 'heleket':
            return p.heleket_webhook(
                {
                    'type': 'payment',
                    'uuid': r['uuid'],
                    'order_id': r['order_id'],
                    'amount': r['amount'],
                    'currency': r['currency'],
                    'status': 'refund_paid',
                    'is_final': True,
                }
            )
        if self.provider == 'cashera':
            return p.cashera_webhook(self._cashera_event('chargeback' if kind == 'chargeback' else 'refunded'))
        if self.provider == 'platega':
            return p.platega_webhook(
                {
                    'id': r['platega_transaction_id'],
                    'status': 'CHARGEBACKED' if kind == 'chargeback' else 'DISPUTED',
                    'payload': r['payload'],
                }
            )
        raise AssertionError(f'{self.provider}: возвраты провайдер не присылает')


def start_payment(stand: Stand, cabinet: Cabinet, provider: str, amount_kopeks: int) -> Payment:
    assert cabinet.user is not None
    topup = cabinet.topup(provider, amount_kopeks, TOPUP_OPTIONS.get(provider))
    assert topup.get('payment_url'), topup
    table = PAYMENT_TABLES[provider]
    row = stand.db.fetchrow(
        f'SELECT * FROM {table} WHERE user_id = $1 ORDER BY id DESC LIMIT 1',
        cabinet.user.id,
    )
    assert row is not None, f'{provider}: кабинет не создал локальную запись платежа'
    return Payment(stand, provider, cabinet.user.id, amount_kopeks, row, topup)


def pay(stand: Stand, cabinet: Cabinet, provider: str, amount_kopeks: int) -> Payment:
    """Пополнение «до конца»: инвойс + успешный вебхук + ожидание зачисления."""
    assert cabinet.user is not None
    before = stand.db.balance(cabinet.user.id)
    payment = start_payment(stand, cabinet, provider, amount_kopeks)
    expect(payment.succeed(), 200)
    wait_until(
        lambda: payment.refresh().get('transaction_id'),
        timeout=30,
        what=f'{provider}: платёж связан с транзакцией',
    )
    assert stand.db.balance(cabinet.user.id) > before
    return payment


# ------------------------------------------------------------------ stand ---


class Stand:
    def __init__(self, data: dict[str, Any]) -> None:
        self.data = data
        self.urls: dict[str, str] = data['urls']
        self.secrets: dict[str, str] = data['secrets']
        self.admin_telegram_id: int = data['admin_telegram_id']
        self.admin_chat_id: int = data['admin_chat_id']
        self.squads: list[dict[str, str]] = data.get('panel_squads') or []
        ports = data['ports']
        self.db = Db(f'postgresql://bot:{self.secrets["bot_db_password"]}@127.0.0.1:{ports["bot_db"]}/bot')
        self.panel_db = Db(
            f'postgresql://panel:{self.secrets["panel_db_password"]}@127.0.0.1:{ports["panel_db"]}/panel'
        )
        self.panel = Panel(self.urls['panel'], self.secrets['panel_api_token'])
        self.tg = FakeTelegram(self)
        self.providers = Providers(self)
        self._admin: Cabinet | None = None

    def telegram_init_data(self, telegram_id: int, *, first_name: str = 'E2E', username: str | None = None) -> str:
        """initData Mini App, подписанная тестовым токеном бота (как это делает Telegram)."""
        user: dict[str, Any] = {'id': telegram_id, 'first_name': first_name, 'language_code': 'ru'}
        if username:
            user['username'] = username
        fields = {
            'query_id': f'AAE{secrets.token_hex(8)}',
            'user': json.dumps(user, separators=(',', ':'), ensure_ascii=False),
            'auth_date': str(int(time.time())),
        }
        check_string = '\n'.join(f'{k}={v}' for k, v in sorted(fields.items()))
        secret = hmac.new(b'WebAppData', self.secrets['bot_token'].encode(), hashlib.sha256).digest()
        fields['hash'] = hmac.new(secret, check_string.encode(), hashlib.sha256).hexdigest()
        return urllib.parse.urlencode(fields)

    def cabinet(self) -> Cabinet:
        return Cabinet(self)

    def admin(self) -> Cabinet:
        if self._admin is None:
            admin = Cabinet(self)
            admin.login_telegram(self.admin_telegram_id, first_name='E2E Admin', username='e2e_admin')
            self._admin = admin
        return self._admin

    def fund(self, user_id: int, amount_kopeks: int) -> None:
        """Деньги на баланс без провайдера (админская корректировка — не реальный платёж)."""
        expect(
            self.admin().post(
                f'/admin/users/{user_id}/balance',
                {'amount_kopeks': amount_kopeks, 'description': 'e2e funding', 'create_transaction': True},
            )
        )
