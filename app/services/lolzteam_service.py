"""Клиент Lolzteam Market Invoice API (prod-api.lzt.market/invoice).

Документация: https://lzt-market.readme.io/reference/paymentsinvoicecreate
Аутентификация — Bearer-токен с правами (scope) ``invoice``.
Вебхук ``url_callback`` приходит POST-запросом с заголовком ``x-secret-key``,
содержащим секретный ключ мерчанта.
"""

from __future__ import annotations

import hmac
import json
from decimal import Decimal
from typing import Any

import aiohttp
import structlog

from app.config import settings


logger = structlog.get_logger(__name__)


class LolzteamAPIError(Exception):
    """API Lolzteam Market ответил ошибкой (4xx/5xx или неполным ответом)."""

    def __init__(self, status_code: int, message: str) -> None:
        self.status_code = status_code
        self.message = message
        super().__init__(f'Lolzteam API error ({status_code}): {message}')


class LolzteamNetworkError(Exception):
    """Ответ не получен: обрыв соединения или таймаут.

    Исход создания инвойса неизвестен — перед повтором сверяемся через GET /invoice
    по нашему payment_id.
    """


class LolzteamService:
    """Асинхронный клиент REST API Lolzteam Market (инвойсы)."""

    MIN_LIFETIME_SECONDS = 300
    MAX_LIFETIME_SECONDS = 43200
    DEFAULT_LIFETIME_SECONDS = 3600

    def __init__(self) -> None:
        self._session: aiohttp.ClientSession | None = None

    @property
    def base_url(self) -> str:
        return (settings.LOLZTEAM_BASE_URL or 'https://prod-api.lzt.market').rstrip('/')

    @property
    def api_token(self) -> str:
        return (settings.LOLZTEAM_API_TOKEN or '').strip()

    @property
    def secret_key(self) -> str:
        return (settings.LOLZTEAM_SECRET_KEY or '').strip()

    @property
    def merchant_id_raw(self) -> str:
        return str(settings.LOLZTEAM_MERCHANT_ID or '').strip()

    def get_merchant_id_int(self) -> int:
        raw = self.merchant_id_raw
        if not raw:
            raise LolzteamAPIError(400, 'LOLZTEAM_MERCHANT_ID is not configured')
        try:
            return int(raw)
        except ValueError as error:
            raise LolzteamAPIError(400, f'Invalid LOLZTEAM_MERCHANT_ID: {raw}') from error

    async def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=30),
            )
        return self._session

    async def close(self) -> None:
        if self._session and not self._session.closed:
            await self._session.close()
            self._session = None

    def _headers(self) -> dict[str, str]:
        return {
            'Authorization': f'Bearer {self.api_token}',
            'Accept': 'application/json',
            'Content-Type': 'application/json',
        }

    @staticmethod
    def _error_message(data: Any) -> str:
        if isinstance(data, dict):
            errors = data.get('errors')
            if isinstance(errors, list) and errors:
                return '; '.join(str(item) for item in errors)
            if isinstance(errors, dict) and errors:
                return '; '.join(f'{k}: {v}' for k, v in errors.items())
            for key in ('error_description', 'message', 'error'):
                val = data.get(key)
                if val:
                    return str(val)
        return str(data)

    @staticmethod
    def _extract_invoice(data: dict[str, Any] | None) -> dict[str, Any] | None:
        if not isinstance(data, dict):
            return None
        invoice = data.get('invoice')
        if isinstance(invoice, dict):
            return invoice
        if data.get('invoice_id') is not None or data.get('url'):
            return data
        return None

    @staticmethod
    def format_amount(amount_kopeks: int) -> int | float:
        """Конвертирует целые минорные единицы (копейки/центы) в сумму для LZT API."""
        dec = (Decimal(int(amount_kopeks)) / Decimal(100)).normalize()
        if dec == dec.to_integral_value():
            return int(dec)
        return float(Decimal(int(amount_kopeks)) / Decimal(100))

    async def _request(
        self,
        method: str,
        path: str,
        *,
        json_payload: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
        allow_404: bool = False,
    ) -> dict[str, Any] | None:
        url = f'{self.base_url}/{path.lstrip("/")}'
        try:
            session = await self._get_session()
            async with session.request(
                method,
                url,
                json=json_payload,
                params=params,
                headers=self._headers(),
            ) as response:
                try:
                    data = await response.json(content_type=None)
                except Exception:
                    text = await response.text()
                    data = {'message': text[:500]}

                if response.status == 404 and allow_404:
                    return None

                if response.status >= 400:
                    message = self._error_message(data)
                    logger.error('Lolzteam API error', url=url, status=response.status, message=message)
                    raise LolzteamAPIError(response.status, message)

                if isinstance(data, dict) and data.get('errors'):
                    message = self._error_message(data)
                    logger.error('Lolzteam API logical error', url=url, status=response.status, message=message)
                    raise LolzteamAPIError(response.status, message)

                return data if isinstance(data, dict) else {'_raw': data}
        except (aiohttp.ClientError, TimeoutError) as error:
            logger.error('Lolzteam API connection error', url=url, error=str(error))
            raise LolzteamNetworkError(str(error)) from error

    async def create_invoice(
        self,
        *,
        payment_id: str,
        amount_kopeks: int,
        currency: str,
        comment: str,
        url_success: str,
        url_callback: str | None = None,
        merchant_id: int | None = None,
        lifetime: int | None = None,
        additional_data: dict[str, Any] | str | None = None,
        is_test: bool = False,
    ) -> dict[str, Any]:
        """POST /invoice — создаёт инвойс в Lolzteam Market и возвращает объект invoice."""
        resolved_merchant_id = merchant_id if merchant_id is not None else self.get_merchant_id_int()
        resolved_currency = (currency or 'rub').strip().lower()
        resolved_lifetime = lifetime if lifetime is not None else settings.LOLZTEAM_INVOICE_LIFETIME
        resolved_lifetime = max(
            self.MIN_LIFETIME_SECONDS,
            min(self.MAX_LIFETIME_SECONDS, int(resolved_lifetime or self.DEFAULT_LIFETIME_SECONDS)),
        )

        payload: dict[str, Any] = {
            'currency': resolved_currency,
            'amount': self.format_amount(amount_kopeks),
            'payment_id': payment_id[:64],
            'comment': (comment or 'Пополнение баланса')[:255],
            'url_success': url_success,
            'merchant_id': resolved_merchant_id,
            'lifetime': resolved_lifetime,
        }
        if url_callback:
            payload['url_callback'] = url_callback
        if additional_data is not None:
            payload['additional_data'] = (
                additional_data
                if isinstance(additional_data, str)
                else json.dumps(additional_data, ensure_ascii=False, separators=(',', ':'))
            )
        if is_test:
            payload['is_test'] = True

        logger.info(
            'Lolzteam create_invoice',
            payment_id=payment_id,
            amount=payload['amount'],
            currency=resolved_currency,
            merchant_id=resolved_merchant_id,
            is_test=is_test,
        )

        data = await self._request('POST', '/invoice', json_payload=payload)
        invoice = self._extract_invoice(data)
        if not invoice or invoice.get('invoice_id') is None or not invoice.get('url'):
            logger.error('Lolzteam create_invoice: неполный ответ', payment_id=payment_id, response_data=data)
            raise LolzteamAPIError(200, f'Incomplete create invoice response: {data}')

        logger.info(
            'Lolzteam invoice created',
            payment_id=payment_id,
            invoice_id=invoice.get('invoice_id'),
            status=invoice.get('status'),
            is_test=bool(invoice.get('is_test')),
        )
        return invoice

    async def get_invoice(
        self,
        *,
        invoice_id: str | int | None = None,
        payment_id: str | None = None,
    ) -> dict[str, Any] | None:
        """GET /invoice — получает статус инвойса по invoice_id или нашему payment_id."""
        params: dict[str, Any] = {}
        if invoice_id is not None and str(invoice_id).strip():
            params['invoice_id'] = str(invoice_id).strip()
        elif payment_id:
            params['payment_id'] = payment_id
        else:
            return None

        data = await self._request('GET', '/invoice', params=params, allow_404=True)
        return self._extract_invoice(data)

    async def create_invoice_reconciled(self, *, payment_id: str, **kwargs: Any) -> dict[str, Any]:
        """Создаёт инвойс с защитой от дублей при сетевом сбое или 5xx/409."""
        try:
            return await self.create_invoice(payment_id=payment_id, **kwargs)
        except LolzteamAPIError as error:
            if error.status_code == 409:
                existing = await self.get_invoice(payment_id=payment_id)
                if existing and existing.get('url'):
                    logger.info(
                        'Lolzteam: payment_id уже существует, используем найденный инвойс', payment_id=payment_id
                    )
                    return existing
                raise
            if error.status_code < 500:
                raise
            logger.warning('Lolzteam: 5xx при создании инвойса, сверяемся по payment_id', payment_id=payment_id)
        except LolzteamNetworkError:
            logger.warning('Lolzteam: ответ на создание не получен, сверяемся по payment_id', payment_id=payment_id)

        existing = await self.get_invoice(payment_id=payment_id)
        if existing and existing.get('url'):
            logger.info('Lolzteam: инвойс уже создался, повтор не нужен', payment_id=payment_id)
            return existing

        try:
            return await self.create_invoice(payment_id=payment_id, **kwargs)
        except (LolzteamAPIError, LolzteamNetworkError):
            recovered = await self.get_invoice(payment_id=payment_id)
            if recovered and recovered.get('url'):
                logger.info('Lolzteam: инвойс найден после неудачного повтора', payment_id=payment_id)
                return recovered
            raise

    def verify_webhook_secret(self, received_secret: str | None) -> bool:
        """Сверяет заголовок ``x-secret-key`` вебхука с секретным ключом мерчанта."""
        secret = self.secret_key
        if not secret:
            logger.error('Lolzteam webhook: не задан LOLZTEAM_SECRET_KEY, проверка невозможна')
            return False

        received = (received_secret or '').strip()
        if not received:
            logger.warning('Lolzteam webhook: отсутствует заголовок x-secret-key')
            return False

        if not hmac.compare_digest(secret, received):
            logger.warning('Lolzteam webhook: неверный x-secret-key')
            return False

        return True


# Singleton instance
lolzteam_service = LolzteamService()
