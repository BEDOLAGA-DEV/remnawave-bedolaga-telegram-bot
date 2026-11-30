"""Payred Merchant API and signed invoice events."""

import hashlib
import hmac
import json
import re
import time
from asyncio import timeout
from urllib.parse import urlsplit

import httpx

from app.config import settings


API_ORIGIN = 'https://api.payred.io'
STATUSES = frozenset({'pending', 'paid', 'expired', 'cancelled'})


class PayredAPIError(RuntimeError):
    """Payred is temporarily unavailable or rejected the request."""


class PayredValidationError(ValueError):
    """Payred returned data that does not match the local invoice."""


def verify_payred_webhook(
    raw_body: bytes, timestamp: str | None, signature: str | None, event_id: str | None, secret: str
) -> dict:
    if (
        not secret
        or not timestamp
        or not re.fullmatch(r'[0-9]{1,12}', timestamp)
        or abs(time.time() - int(timestamp)) > 300
        or not signature
        or not re.fullmatch(r'v1=[0-9a-f]{64}', signature)
        or not event_id
    ):
        raise PayredValidationError('Invalid webhook headers')
    digest = hmac.new(secret.encode(), timestamp.encode() + b'.' + raw_body, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(signature, 'v1=' + digest):
        raise PayredValidationError('Invalid webhook signature')
    try:
        event = json.loads(raw_body)
    except (ValueError, RecursionError) as error:
        raise PayredValidationError('Invalid webhook JSON') from error
    if not isinstance(event, dict) or event.get('eventId') != event_id:
        raise PayredValidationError('Invalid webhook event ID')
    return event


def valid_https_url(url: str | None, *, host: str | None = None) -> bool:
    if not url or any(ord(char) <= 32 or ord(char) == 127 for char in url):
        return False
    try:
        parsed = urlsplit(url)
        return bool(
            parsed.scheme == 'https'
            and parsed.hostname
            and (host is None or parsed.hostname == host)
            and parsed.port in (None, 443)
            and parsed.username is None
            and parsed.password is None
            and not parsed.fragment
        )
    except ValueError:
        return False


async def _request(method: str, path: str, **kwargs) -> dict:
    key = settings.PAYRED_API_KEY
    if not key or not key.startswith('pr_live_'):
        raise PayredAPIError('Payred live API key is unavailable')
    try:
        async with timeout(3.5):
            async with httpx.AsyncClient(base_url=API_ORIGIN, headers={'Authorization': f'Bearer {key}'}) as client:
                response = await client.request(method, path, **kwargs)
                response.raise_for_status()
                result = response.json()
    except (TimeoutError, httpx.HTTPError, ValueError) as error:
        raise PayredAPIError('Payred invoice API request failed') from error
    if not isinstance(result, dict):
        raise PayredValidationError('Invalid invoice response')
    return result


async def create_invoice(
    order_id: str, amount_kopeks: int, description: str, return_url: str | None = None, cancel_url: str | None = None
) -> dict:
    rubles, kopeks = divmod(amount_kopeks, 100)
    document = {
        'environment': 'live',
        'paymentMode': 'choice',
        'orderId': order_id,
        'amount': f'{rubles}.{kopeks:02d}',
        'currency': 'RUB',
        'description': description[:500],
        'webhookUrl': settings.PAYRED_WEBHOOK_URL,
    }
    if valid_https_url(return_url):
        document['returnUrl'] = return_url
    if valid_https_url(cancel_url):
        document['cancelUrl'] = cancel_url
    return await _request('POST', '/v1/invoices', json=document, headers={'Idempotency-Key': order_id})


async def get_invoice(invoice_id: int) -> dict:
    if type(invoice_id) is not int or not 0 < invoice_id < 2**63:
        raise PayredValidationError('Invalid invoice ID')
    return await _request('GET', f'/v1/invoices/{invoice_id}')
