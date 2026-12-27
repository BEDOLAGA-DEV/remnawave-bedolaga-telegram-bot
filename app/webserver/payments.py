from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
from contextlib import aclosing
from decimal import Decimal, InvalidOperation

import structlog
from aiogram import Bot
from fastapi import APIRouter, Request, Response, status
from fastapi.responses import JSONResponse

from app.config import settings
from app.database.crud.mulenpay import get_mulenpay_payment_by_mulen_id
from app.database.database import get_db
from app.external import yookassa_webhook as yookassa_webhook_module
from app.external.heleket_webhook import HeleketWebhookHandler
from app.external.pal24_client import Pal24APIError
from app.external.tribute import TributeService as TributeAPI
from app.external.wata_webhook import WataWebhookHandler
from app.logging_safety import webhook_fields
from app.services.pal24_service import Pal24Service
from app.services.payment_service import PaymentService
from app.services.tribute_service import TributeService
from app.webapi.dependencies import has_valid_api_token


logger = structlog.get_logger(__name__)

# Strong refs to fire-and-forget webhook background tasks so they are not
# garbage-collected mid-execution (per asyncio.create_task docs).
_webhook_bg_tasks: set[asyncio.Task] = set()


def _spawn_webhook_bg(coro) -> None:
    task = asyncio.create_task(coro)
    _webhook_bg_tasks.add(task)
    task.add_done_callback(_webhook_bg_tasks.discard)


async def drain_webhook_bg_tasks(timeout: float = 30.0) -> None:
    """Дождаться фоновых обработчиков вебхуков перед остановкой процесса.

    Вебхук отвечает 200 сразу после проверки подписи, то есть провайдер уже
    считает коллбек доставленным и повторять его не будет. Уйти в shutdown с
    незавершёнными задачами значит потерять зачисление: деньги у провайдера
    прошли, у нас — нет, и никто об этом не узнает.

    Ждём с потолком, чтобы застрявшая задача не держала выкат бесконечно;
    что не успело — пишем ошибкой, по ней платёж можно найти руками.
    """
    pending = [task for task in _webhook_bg_tasks if not task.done()]
    if not pending:
        return

    logger.info('Дожидаемся фоновой обработки вебхуков перед остановкой', count=len(pending))
    _, still_pending = await asyncio.wait(pending, timeout=timeout)
    if still_pending:
        logger.error(
            'Фоновая обработка вебхуков не завершилась за отведённое время — '
            'зачисление могло не примениться, проверьте платежи вручную',
            count=len(still_pending),
        )


def _create_cors_response() -> Response:
    return Response(
        status_code=status.HTTP_200_OK,
        headers={
            'Access-Control-Allow-Origin': '*',
            'Access-Control-Allow-Methods': 'POST, GET, OPTIONS',
            'Access-Control-Allow-Headers': 'Content-Type, trbt-signature, Crypto-Pay-API-Signature, X-MulenPay-Signature, Authorization',
        },
    )


def _verify_mulenpay_signature(request: Request, raw_body: bytes) -> bool:
    """Verify a body-level MulenPay signature when the callback carries one.

    MulenPay payment creation and some callback variants use a SHA1 ``sign``
    field computed over the JSON values plus the secret key.  A callback with a
    present but invalid ``sign`` must stay fail-closed.  A callback without
    ``sign`` returns ``False`` here. This legacy checksum never authorizes
    credit: both signed and unsigned callbacks require a separate
    API-key-authenticated provider re-check.

    ``request`` is accepted (and unused) to keep the call-site stable.
    """
    secret_key = settings.MULENPAY_SECRET_KEY
    display_name = settings.get_mulenpay_display_name()

    if not secret_key:
        logger.warning('MulenPay webhook: secret key is not configured', display_name=display_name)
        return False

    try:
        payload = json.loads(raw_body.decode('utf-8'))
    except (json.JSONDecodeError, UnicodeDecodeError):
        logger.warning('MulenPay webhook: cannot parse JSON body for signature check', display_name=display_name)
        return False

    if not isinstance(payload, dict) or not payload:
        logger.warning('MulenPay webhook: payload is not a non-empty JSON object', display_name=display_name)
        return False

    received_sign = payload.get('sign')
    if not isinstance(received_sign, str) or not received_sign:
        return False

    # Iterate insertion order (json.loads preserves wire order since Python 3.7),
    # excluding the 'sign' field itself. Matches official SDK exactly.
    data_str = ''.join(str(value) for key, value in payload.items() if key != 'sign')
    expected = hashlib.sha1((data_str + secret_key).encode('utf-8')).hexdigest()

    if hmac.compare_digest(received_sign.lower(), expected.lower()):
        return True

    logger.warning('MulenPay webhook: invalid signature', display_name=display_name)
    return False


# Bound concurrent payment-callback processing. Each callback holds a DB session
# for its whole processing duration (incl. external calls to the panel/provider).
# A burst of provider webhooks (e.g. a daily recurring-charge run firing 100+
# callbacks/min) would otherwise open a session per callback and exhaust the
# connection pool, starving the cabinet/admin API. Excess callbacks wait for a
# slot (without holding a DB connection); providers retry on timeout and
# processing is idempotent per order id.
_WEBHOOK_CALLBACK_CONCURRENCY = 16
_webhook_callback_semaphore: asyncio.Semaphore | None = None

_MULENPAY_UNSIGNED_PROCESSED = 'processed'
_MULENPAY_UNSIGNED_REJECTED = 'rejected'
_MULENPAY_UNSIGNED_RETRY = 'retry'
_MULENPAY_UNSIGNED_FAILED = 'failed'


def _get_webhook_callback_semaphore() -> asyncio.Semaphore:
    # Lazily created inside the running loop to avoid binding to the wrong loop.
    global _webhook_callback_semaphore
    if _webhook_callback_semaphore is None:
        _webhook_callback_semaphore = asyncio.Semaphore(_WEBHOOK_CALLBACK_CONCURRENCY)
    return _webhook_callback_semaphore


async def _process_payment_service_callback(
    payment_service: PaymentService,
    payload: dict,
    method_name: str,
) -> bool:
    async with _get_webhook_callback_semaphore():
        db_generator = get_db()
        try:
            db = await db_generator.__anext__()
        except StopAsyncIteration:  # pragma: no cover - defensive guard
            return False

        try:
            process_callback = getattr(payment_service, method_name)
            return await process_callback(db, payload)
        finally:
            try:
                await db_generator.__anext__()
            except StopAsyncIteration:
                pass


def _alert_platega_reversal_failure(payload) -> None:
    """Platega повторяет доставку при ошибке (docs.platega.com); сбой сторно — тревога админам."""
    status_value = str((payload or {}).get('status') or '').upper() if isinstance(payload, dict) else ''
    if status_value in {'CHARGEBACKED', 'PARTIALLY_REFUNDED'}:
        from app.services.payment.provider_reversals import alert_failed

        alert_failed('platega', status=status_value)


def _is_reversal_event(provider: str, payload: dict) -> bool:
    """Уведомление о возврате/чарджбэке — его обрабатываем сразу, а не фоном после 200."""
    if not isinstance(payload, dict):
        return False
    status_value = str(payload.get('status') or '')
    if provider == 'antilopay':
        return payload.get('type') == 'refund' or status_value.upper() in {'CHARGEBACK', 'REVERSED'}
    if provider == 'rollypay':
        from app.services.payment.rollypay import ROLLYPAY_CHARGEBACK_EVENTS, ROLLYPAY_REFUND_EVENTS

        return payload.get('event_type') in ROLLYPAY_CHARGEBACK_EVENTS | ROLLYPAY_REFUND_EVENTS or status_value in {
            'chargeback',
            'refunded',
        }
    if provider == 'overpay':
        from app.services.payment.overpay import OVERPAY_REVERSAL_STATUSES

        return status_value in OVERPAY_REVERSAL_STATUSES
    if provider == 'etoplatezhi':
        from app.services.payment.etoplatezhi import ETOPLATEZHI_REVERSAL_STATUSES

        payment = payload.get('payment') if isinstance(payload.get('payment'), dict) else {}
        return payment.get('status') in ETOPLATEZHI_REVERSAL_STATUSES
    if provider in {'tabpay', 'paritypay'}:
        return status_value.strip().upper() == 'REFUNDED'
    return False


async def _process_reversal_event(payment_service, payload: dict, method_name: str, provider: str) -> JSONResponse:
    """Возврат/чарджбэк — синхронно; сбой — не-200 (шлюз повторит) и тревога админам.

    Шлюзы повторяют доставку при не-2xx (TabPay, ParityPay, RollyPay, Antilopay,
    Etoplatezhi, Platega, CisPay — по их документации). Overpay повторы не
    документирует: его неподтверждённый возврат повторяет сам бот (автопроверка).
    """
    try:
        success = await _process_payment_service_callback(payment_service, payload, method_name)
    except Exception as error:
        logger.exception('Обработка возврата у провайдера упала', provider=provider, error=error)
        success = False
    if success:
        return JSONResponse({'status': True}, status_code=status.HTTP_200_OK)
    from app.services.payment.provider_reversals import alert_failed

    alert_failed(provider, status=str(payload.get('status') or payload.get('event_type') or ''))
    return JSONResponse({'status': False}, status_code=status.HTTP_500_INTERNAL_SERVER_ERROR)


def _mulenpay_amount_to_kopeks(value: object) -> int | None:
    """Convert a provider amount to exact kopeks without float rounding."""
    try:
        amount = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return None

    if not amount.is_finite():
        return None

    kopeks = amount * 100
    if kopeks != kopeks.to_integral_value():
        return None
    return int(kopeks)


def _extract_mulenpay_remote_payment(response: object) -> dict | None:
    if not isinstance(response, dict):
        return None
    if response.get('success') and isinstance(response.get('payment'), dict):
        return response['payment']
    if 'id' in response and 'status' in response:
        return response
    return None


def _build_verified_mulenpay_callback_payload(
    payment_service: PaymentService,
    local_payment,
    remote_payment: dict,
) -> dict | None:
    """Build a callback only after provider identity, amount and currency match."""
    try:
        local_provider_id = int(local_payment.mulen_payment_id)
        remote_provider_id = int(remote_payment.get('id'))
        local_amount_kopeks = int(local_payment.amount_kopeks)
        remote_status_code = int(remote_payment.get('status'))
    except (TypeError, ValueError):
        return None

    if remote_provider_id != local_provider_id:
        return None
    if _mulenpay_amount_to_kopeks(remote_payment.get('amount')) != local_amount_kopeks:
        return None

    local_currency = str(getattr(local_payment, 'currency', 'RUB') or 'RUB').casefold()
    remote_currency = str(remote_payment.get('currency') or '').casefold()
    if not remote_currency or remote_currency != local_currency:
        return None

    mapped_status = payment_service._map_mulenpay_status(remote_status_code)
    if mapped_status == 'unknown':
        return None

    # Do not trust or require webhook/remote UUID here.  The provider payment ID
    # was persisted when the payment was created, and is the stable lookup key;
    # the authenticated provider response is the source of truth for status.
    return {
        'id': remote_provider_id,
        'amount': remote_payment.get('amount'),
        'currency': remote_payment.get('currency'),
        'payment_status': mapped_status,
    }


def _looks_like_unsigned_mulenpay_callback(payload: object) -> bool:
    if not isinstance(payload, dict):
        return False
    if payload.get('id') is None or 'amount' not in payload or 'currency' not in payload:
        return False
    return any(key in payload for key in ('payment_status', 'status', 'paymentStatus'))


async def _process_unsigned_mulenpay_callback(payment_service: PaymentService, payload: dict) -> str:
    """Treat any callback only as a trigger for authenticated API verification."""
    try:
        provider_id = int(payload.get('id'))
    except (TypeError, ValueError):
        return _MULENPAY_UNSIGNED_REJECTED
    if provider_id <= 0:
        return _MULENPAY_UNSIGNED_REJECTED

    async with _get_webhook_callback_semaphore():
        db_generator = get_db()
        try:
            db = await db_generator.__anext__()
        except StopAsyncIteration:  # pragma: no cover - defensive guard
            return _MULENPAY_UNSIGNED_RETRY

        try:
            try:
                local_payment = await get_mulenpay_payment_by_mulen_id(db, provider_id)
            except Exception as error:
                logger.warning(
                    'MulenPay webhook: не удалось проверить локальный платёж',
                    error_type=type(error).__name__,
                )
                return _MULENPAY_UNSIGNED_RETRY

            if local_payment is None:
                return _MULENPAY_UNSIGNED_REJECTED

            # Платёж уже зачислен — перепроверять нечего. Id идут подряд, а этот путь
            # не требует секрета: иначе перебор id гонял бы бота в API провайдера
            # за каждым давно оплаченным платежом.
            if getattr(local_payment, 'is_paid', False):
                return _MULENPAY_UNSIGNED_PROCESSED

            provider = getattr(payment_service, 'mulenpay_service', None)
            if provider is None:
                return _MULENPAY_UNSIGNED_RETRY

            try:
                response = await provider.get_payment(provider_id)
            except Exception as error:
                logger.warning(
                    'MulenPay webhook: API-проверка временно недоступна',
                    error_type=type(error).__name__,
                )
                return _MULENPAY_UNSIGNED_RETRY

            remote_payment = _extract_mulenpay_remote_payment(response)
            if remote_payment is None:
                return _MULENPAY_UNSIGNED_RETRY

            verified_payload = _build_verified_mulenpay_callback_payload(
                payment_service,
                local_payment,
                remote_payment,
            )
            if verified_payload is None:
                logger.warning('MulenPay webhook не прошёл проверку id/суммы/валюты через API')
                return _MULENPAY_UNSIGNED_REJECTED

            try:
                success = await payment_service.process_mulenpay_callback(db, verified_payload)
            except Exception as error:
                logger.exception(
                    'MulenPay webhook: ошибка обработки подтверждённого платежа',
                    error_type=type(error).__name__,
                )
                return _MULENPAY_UNSIGNED_FAILED

            return _MULENPAY_UNSIGNED_PROCESSED if success else _MULENPAY_UNSIGNED_FAILED
        finally:
            try:
                await db_generator.__anext__()
            except StopAsyncIteration:
                pass


async def _parse_pal24_payload(request: Request) -> dict[str, str]:
    try:
        if request.headers.get('content-type', '').startswith('application/json'):
            data = await request.json()
            if isinstance(data, dict):
                return {str(k): str(v) for k, v in data.items()}
    except json.JSONDecodeError:
        logger.debug('Pal24 webhook JSON payload не удалось распарсить')

    form = await request.form()
    if form:
        return {str(k): str(v) for k, v in form.multi_items()}

    raw_body = (await request.body()).decode('utf-8')
    if raw_body:
        try:
            data = json.loads(raw_body)
            if isinstance(data, dict):
                return {str(k): str(v) for k, v in data.items()}
        except json.JSONDecodeError:
            logger.debug('Pal24 webhook body не удалось распарсить как JSON', body_length=len(raw_body))

    return {}


def create_payment_router(bot: Bot, payment_service: PaymentService) -> APIRouter | None:
    """Роутер вебхуков платёжных провайдеров.

    Маршруты монтируются по ``is_X_configured()`` — по наличию учётных данных,
    а НЕ по флагу включения. Флаг переключают из админки в рантайме
    (``setattr(settings, ...)``), меню оплаты его перечитывает на каждой
    отрисовке, а маршруты FastAPI фиксируются один раз на старте процесса.
    Из-за этого провайдер, выключенный в момент перезапуска, после включения
    появлялся в меню и принимал оплату, но его вебхук отвечал 404: платёж
    проходил, зачисления не было и в логах бота не было ничего — запрос до
    него не доходил.

    Учётные данные при этом никуда не деваются, пока оператор щёлкает
    тумблером, так что маршрут остаётся живым. Побочно чинится и обратное:
    коллбек по платежу, начатому до выключения провайдера, теперь доезжает,
    а не теряется вместе с деньгами.
    """
    router = APIRouter()
    routes_registered = False

    if settings.is_anore_configured():
        from app.webserver.anore import register_anore_webhook

        register_anore_webhook(router, payment_service)
        routes_registered = True

    if settings.is_payhot_configured():
        from app.webserver.payhot import register_payhot_webhook

        register_payhot_webhook(router, payment_service)
        routes_registered = True

    if settings.is_apple_iap_configured():
        from app.webserver.apple_iap import create_apple_iap_router

        router.include_router(create_apple_iap_router(bot))
        routes_registered = True

    if settings.is_tribute_configured():
        tribute_service = TributeService(bot)
        tribute_api = TributeAPI()

        @router.options(settings.TRIBUTE_WEBHOOK_PATH)
        async def tribute_options() -> Response:
            return _create_cors_response()

        @router.post(settings.TRIBUTE_WEBHOOK_PATH)
        async def tribute_webhook(request: Request) -> JSONResponse:
            raw_body = await request.body()
            if not raw_body:
                return JSONResponse(
                    {'status': 'error', 'reason': 'empty_body'}, status_code=status.HTTP_400_BAD_REQUEST
                )

            payload = raw_body.decode('utf-8')

            signature = request.headers.get('trbt-signature')
            if not signature:
                return JSONResponse(
                    {'status': 'error', 'reason': 'missing_signature'},
                    status_code=status.HTTP_401_UNAUTHORIZED,
                )

            if not settings.TRIBUTE_API_KEY:
                logger.error('Tribute webhook received but API key is not configured, rejecting')
                return JSONResponse(
                    {'status': 'error', 'reason': 'service_not_configured'},
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                )

            if not tribute_api.verify_webhook_signature(payload, signature):
                return JSONResponse(
                    {'status': 'error', 'reason': 'invalid_signature'},
                    status_code=status.HTTP_401_UNAUTHORIZED,
                )

            try:
                json.loads(payload)
            except json.JSONDecodeError:
                return JSONResponse(
                    {'status': 'error', 'reason': 'invalid_json'},
                    status_code=status.HTTP_400_BAD_REQUEST,
                )

            try:
                result = await tribute_service.process_webhook(payload)
                if result:
                    return JSONResponse({'status': 'ok', 'result': result})

                error = ValueError('Tribute webhook processing returned empty result')
                logger.error('Tribute webhook processing failed', error=error)
                return JSONResponse(
                    {'status': 'error', 'reason': 'processing_failed'},
                    status_code=status.HTTP_400_BAD_REQUEST,
                )
            except Exception as e:
                logger.exception('Tribute webhook processing error', e=e)
                # 5xx — Tribute повторит доставку (~сутки); зачисление идемпотентно по payment_id
                return JSONResponse(
                    {'status': 'error', 'reason': 'processing_failed'},
                    status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                )

        routes_registered = True

    if settings.is_mulenpay_configured():

        @router.options(settings.MULENPAY_WEBHOOK_PATH)
        async def mulenpay_options() -> Response:
            return _create_cors_response()

        @router.post(settings.MULENPAY_WEBHOOK_PATH)
        async def mulenpay_webhook(request: Request) -> JSONResponse:
            raw_body = await request.body()
            if not raw_body:
                return JSONResponse(
                    {'status': 'error', 'reason': 'empty_body'}, status_code=status.HTTP_400_BAD_REQUEST
                )

            try:
                payload = json.loads(raw_body.decode('utf-8'))
            except (json.JSONDecodeError, UnicodeDecodeError):
                return JSONResponse(
                    {'status': 'error', 'reason': 'invalid_signature'},
                    status_code=status.HTTP_401_UNAUTHORIZED,
                )

            # SHA-1 is required by the provider's wire protocol, but cannot
            # authorize credit. All callbacks must use the authenticated API
            # response; a present invalid sign still fails before any API call.
            if (
                not isinstance(payload, dict)
                or ('sign' in payload and not _verify_mulenpay_signature(request, raw_body))
                or not _looks_like_unsigned_mulenpay_callback(payload)
            ):
                return JSONResponse(
                    {'status': 'error', 'reason': 'invalid_signature'},
                    status_code=status.HTTP_401_UNAUTHORIZED,
                )

            outcome = await _process_unsigned_mulenpay_callback(payment_service, payload)
            if outcome == _MULENPAY_UNSIGNED_PROCESSED:
                logger.info('MulenPay webhook подтверждён через API')
                return JSONResponse({'status': 'ok'})
            if outcome == _MULENPAY_UNSIGNED_RETRY:
                return JSONResponse(
                    {'status': 'error', 'reason': 'verification_unavailable'},
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                )
            if outcome == _MULENPAY_UNSIGNED_FAILED:
                return JSONResponse(
                    {'status': 'error', 'reason': 'processing_failed'},
                    status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                )
            return JSONResponse(
                {'status': 'error', 'reason': 'verification_failed'},
                status_code=status.HTTP_401_UNAUTHORIZED,
            )

        routes_registered = True

    if settings.is_cryptobot_configured():

        @router.options(settings.CRYPTOBOT_WEBHOOK_PATH)
        async def cryptobot_options() -> Response:
            return _create_cors_response()

        @router.post(settings.CRYPTOBOT_WEBHOOK_PATH)
        async def cryptobot_webhook(request: Request) -> JSONResponse:
            raw_body = await request.body()
            if not raw_body:
                return JSONResponse(
                    {'status': 'error', 'reason': 'empty_body'}, status_code=status.HTTP_400_BAD_REQUEST
                )

            payload_text = raw_body.decode('utf-8')
            try:
                payload = json.loads(payload_text)
            except json.JSONDecodeError:
                return JSONResponse(
                    {'status': 'error', 'reason': 'invalid_json'},
                    status_code=status.HTTP_400_BAD_REQUEST,
                )

            signature = request.headers.get('Crypto-Pay-API-Signature')
            secret = settings.CRYPTOBOT_API_TOKEN
            if not secret:
                logger.error('CryptoBot webhook received but API token is not configured, rejecting')
                return JSONResponse(
                    {'status': 'error', 'reason': 'service_not_configured'},
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                )

            if not signature:
                return JSONResponse(
                    {'status': 'error', 'reason': 'missing_signature'},
                    status_code=status.HTTP_401_UNAUTHORIZED,
                )

            from app.external.cryptobot import CryptoBotService

            if not CryptoBotService().verify_webhook_signature(payload_text, signature):
                return JSONResponse(
                    {'status': 'error', 'reason': 'invalid_signature'},
                    status_code=status.HTTP_401_UNAUTHORIZED,
                )

            try:
                success = await _process_payment_service_callback(
                    payment_service,
                    payload,
                    'process_cryptobot_webhook',
                )
                if success:
                    return JSONResponse({'status': 'ok'})

                logger.error(
                    'CryptoBot webhook processing failed',
                    payload=payload.get('payload', {}).get('invoice_id'),
                )
                return JSONResponse(
                    {'status': 'error', 'reason': 'processing_failed'},
                    status_code=status.HTTP_400_BAD_REQUEST,
                )
            except Exception as e:
                logger.exception('CryptoBot webhook processing error', e=e)
                return JSONResponse(
                    {'status': 'error', 'reason': 'processing_failed'},
                    status_code=status.HTTP_400_BAD_REQUEST,
                )

        routes_registered = True

    if settings.is_yookassa_configured():

        @router.options(settings.YOOKASSA_WEBHOOK_PATH)
        async def yookassa_options() -> Response:
            return Response(
                status_code=status.HTTP_200_OK,
                headers={
                    'Access-Control-Allow-Origin': '*',
                    'Access-Control-Allow-Methods': 'POST, GET, OPTIONS',
                    'Access-Control-Allow-Headers': 'Content-Type, X-YooKassa-Signature, Signature',
                },
            )

        @router.get(settings.YOOKASSA_WEBHOOK_PATH)
        async def yookassa_health() -> JSONResponse:
            return JSONResponse(
                {
                    'status': 'ok',
                    'service': 'yookassa_webhook',
                    'enabled': settings.is_yookassa_enabled(),
                }
            )

        @router.post(settings.YOOKASSA_WEBHOOK_PATH)
        async def yookassa_webhook(request: Request) -> JSONResponse:
            # IP-гейт — первый барьер; его можно отключить (YOOKASSA_SKIP_IP_CHECK) за
            # Anti-DDoS/прокси, который не пробрасывает адрес отправителя. Подлинность
            # платежа в любом режиме подтверждает обязательный запрос в API ЮKassa
            # внутри process_yookassa_webhook — без подтверждения начисления нет.
            if not settings.YOOKASSA_SKIP_IP_CHECK:
                client_ip = yookassa_webhook_module.resolve_webhook_client_ip(
                    request.client.host if request.client else None,
                    forwarded_for=request.headers.get('X-Forwarded-For'),
                    real_ip=request.headers.get('X-Real-IP'),
                    cf_connecting_ip=request.headers.get('Cf-Connecting-Ip'),
                )

                if client_ip is None:
                    return JSONResponse(
                        {'status': 'error', 'reason': 'unknown_ip'},
                        status_code=status.HTTP_403_FORBIDDEN,
                    )

                if not yookassa_webhook_module.is_yookassa_ip_allowed(client_ip):
                    return JSONResponse(
                        {'status': 'error', 'reason': 'forbidden_ip'},
                        status_code=status.HTTP_403_FORBIDDEN,
                    )

            body_bytes = await request.body()
            if not body_bytes:
                return JSONResponse(
                    {'status': 'error', 'reason': 'empty_body'}, status_code=status.HTTP_400_BAD_REQUEST
                )

            body = body_bytes.decode('utf-8')

            signature = request.headers.get('Signature') or request.headers.get('X-YooKassa-Signature')
            if signature:
                logger.info('ℹ️ Получена подпись YooKassa')

            try:
                webhook_data = json.loads(body)
            except json.JSONDecodeError:
                return JSONResponse(
                    {'status': 'error', 'reason': 'invalid_json'},
                    status_code=status.HTTP_400_BAD_REQUEST,
                )

            event_type = webhook_data.get('event')
            if not event_type:
                return JSONResponse(
                    {'status': 'error', 'reason': 'missing_event'},
                    status_code=status.HTTP_400_BAD_REQUEST,
                )

            if event_type not in {
                'payment.succeeded',
                'payment.waiting_for_capture',
                'payment.canceled',
                'refund.succeeded',
            }:
                return JSONResponse({'status': 'ok', 'ignored': event_type})

            try:
                success = await _process_payment_service_callback(
                    payment_service,
                    webhook_data,
                    'process_yookassa_refund_webhook'
                    if event_type == 'refund.succeeded'
                    else 'process_yookassa_webhook',
                )
                if success:
                    return JSONResponse({'status': 'ok'})

                payment_id = webhook_data.get('object', {}).get('id', 'unknown')
                logger.error('YooKassa webhook processing failed', payment_id=payment_id)
                return JSONResponse(
                    {'status': 'error', 'reason': 'processing_failed'},
                    status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                )
            except Exception as e:
                logger.exception('YooKassa webhook processing error', e=e)
                return JSONResponse(
                    {'status': 'error', 'reason': 'processing_failed'},
                    status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                )

        routes_registered = True

    if settings.is_wata_configured():
        wata_handler = WataWebhookHandler(payment_service)

        @router.options(settings.WATA_WEBHOOK_PATH)
        async def wata_options() -> Response:
            return Response(
                status_code=status.HTTP_200_OK,
                headers={
                    'Access-Control-Allow-Origin': '*',
                    'Access-Control-Allow-Methods': 'POST, GET, OPTIONS',
                    'Access-Control-Allow-Headers': 'Content-Type, X-Signature',
                },
            )

        @router.get(settings.WATA_WEBHOOK_PATH)
        async def wata_health() -> JSONResponse:
            return JSONResponse(
                {
                    'status': 'ok',
                    'service': 'wata_webhook',
                    'enabled': settings.is_wata_enabled(),
                }
            )

        @router.post(settings.WATA_WEBHOOK_PATH)
        async def wata_webhook(request: Request) -> JSONResponse:
            raw_body = await request.body()
            if not raw_body:
                return JSONResponse(
                    {'status': 'error', 'reason': 'empty_body'}, status_code=status.HTTP_400_BAD_REQUEST
                )

            signature = request.headers.get('X-Signature') or ''
            if not await wata_handler._verify_signature(raw_body.decode('utf-8'), signature):  # type: ignore[attr-defined]
                return JSONResponse(
                    {'status': 'error', 'reason': 'invalid_signature'},
                    status_code=status.HTTP_401_UNAUTHORIZED,
                )

            try:
                payload = json.loads(raw_body.decode('utf-8'))
            except json.JSONDecodeError:
                return JSONResponse(
                    {'status': 'error', 'reason': 'invalid_json'},
                    status_code=status.HTTP_400_BAD_REQUEST,
                )

            try:
                success = await _process_payment_service_callback(
                    payment_service,
                    payload,
                    'process_wata_webhook',
                )
                if success:
                    return JSONResponse({'status': 'ok'})

                order_id = payload.get('orderId') or payload.get('order_id') or 'unknown'
                logger.error('Wata webhook processing failed', order_id=order_id)
                return JSONResponse(
                    {'status': 'error', 'reason': 'not_processed'},
                    status_code=status.HTTP_400_BAD_REQUEST,
                )
            except Exception as e:
                logger.exception('Wata webhook processing error', e=e)
                return JSONResponse(
                    {'status': 'error', 'reason': 'not_processed'},
                    status_code=status.HTTP_400_BAD_REQUEST,
                )

        routes_registered = True

    if settings.is_heleket_configured():
        heleket_handler = HeleketWebhookHandler(payment_service)

        @router.options(settings.HELEKET_WEBHOOK_PATH)
        async def heleket_options() -> Response:
            return Response(
                status_code=status.HTTP_200_OK,
                headers={
                    'Access-Control-Allow-Origin': '*',
                    'Access-Control-Allow-Methods': 'POST, GET, OPTIONS',
                    'Access-Control-Allow-Headers': 'Content-Type, Authorization',
                },
            )

        @router.get(settings.HELEKET_WEBHOOK_PATH)
        async def heleket_health() -> JSONResponse:
            return JSONResponse(
                {
                    'status': 'ok',
                    'service': 'heleket_webhook',
                    'enabled': settings.is_heleket_enabled(),
                }
            )

        @router.post(settings.HELEKET_WEBHOOK_PATH)
        async def heleket_webhook(request: Request) -> JSONResponse:
            try:
                payload = await request.json()
            except json.JSONDecodeError:
                return JSONResponse(
                    {'status': 'error', 'reason': 'invalid_json'},
                    status_code=status.HTTP_400_BAD_REQUEST,
                )

            if not heleket_handler.service.verify_webhook_signature(payload):
                return JSONResponse(
                    {'status': 'error', 'reason': 'invalid_signature'},
                    status_code=status.HTTP_401_UNAUTHORIZED,
                )

            try:
                success = await _process_payment_service_callback(
                    payment_service,
                    payload,
                    'process_heleket_webhook',
                )
                if success:
                    return JSONResponse({'status': 'ok'})

                uuid_val = payload.get('uuid', 'unknown')
                logger.error('Heleket webhook processing failed', uuid_val=uuid_val)
                return JSONResponse(
                    {'status': 'error', 'reason': 'not_processed'},
                    status_code=status.HTTP_400_BAD_REQUEST,
                )
            except Exception as e:
                logger.exception('Heleket webhook processing error', e=e)
                return JSONResponse(
                    {'status': 'error', 'reason': 'not_processed'},
                    status_code=status.HTTP_400_BAD_REQUEST,
                )

        routes_registered = True

    if settings.is_pal24_configured():
        pal24_service = Pal24Service()

        @router.options(settings.PAL24_WEBHOOK_PATH)
        async def pal24_options() -> Response:
            return Response(
                status_code=status.HTTP_200_OK,
                headers={
                    'Access-Control-Allow-Origin': '*',
                    'Access-Control-Allow-Methods': 'POST, GET, OPTIONS',
                    'Access-Control-Allow-Headers': 'Content-Type',
                },
            )

        @router.get(settings.PAL24_WEBHOOK_PATH)
        async def pal24_health() -> JSONResponse:
            return JSONResponse(
                {
                    'status': 'ok',
                    'service': 'pal24_webhook',
                    'enabled': settings.is_pal24_enabled(),
                }
            )

        @router.post(settings.PAL24_WEBHOOK_PATH)
        async def pal24_webhook(request: Request) -> JSONResponse:
            if not pal24_service.is_configured:
                return JSONResponse(
                    {'status': 'error', 'reason': 'service_not_configured'},
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                )

            payload = await _parse_pal24_payload(request)
            if not payload:
                return JSONResponse(
                    {'status': 'error', 'reason': 'empty_payload'},
                    status_code=status.HTTP_400_BAD_REQUEST,
                )

            try:
                parsed_payload = pal24_service.parse_callback(payload)
            except Pal24APIError:
                return JSONResponse(
                    {'status': 'error', 'reason': 'invalid_payload'},
                    status_code=status.HTTP_400_BAD_REQUEST,
                )

            try:
                success = await _process_payment_service_callback(
                    payment_service,
                    parsed_payload,
                    'process_pal24_callback',
                )
                if success:
                    return JSONResponse({'status': 'ok'})

                bill_id = parsed_payload.get('bill_id', 'unknown')
                logger.error('Pal24 webhook processing failed', bill_id=bill_id)
                return JSONResponse(
                    {'status': 'error', 'reason': 'not_processed'},
                    status_code=status.HTTP_400_BAD_REQUEST,
                )
            except Exception as e:
                logger.exception('Pal24 webhook processing error', e=e)
                return JSONResponse(
                    {'status': 'error', 'reason': 'not_processed'},
                    status_code=status.HTTP_400_BAD_REQUEST,
                )

        routes_registered = True

    if settings.is_platega_configured():

        @router.get(settings.PLATEGA_WEBHOOK_PATH)
        async def platega_health() -> JSONResponse:
            return JSONResponse(
                {
                    'status': 'ok',
                    'service': 'platega_webhook',
                    'enabled': settings.is_platega_enabled(),
                }
            )

        @router.post(settings.PLATEGA_WEBHOOK_PATH)
        async def platega_webhook(request: Request) -> JSONResponse:
            merchant_id = request.headers.get('X-MerchantId', '')
            secret = request.headers.get('X-Secret', '')
            raw_body = await request.body()
            if not merchant_id and not secret and not raw_body.strip():
                logger.info('Platega webhook verification ping (no auth headers, empty body)')
                return JSONResponse({'status': 'ok'})
            expected_merchant_id = settings.PLATEGA_MERCHANT_ID or ''
            expected_secret = settings.PLATEGA_SECRET or ''
            # Пустые креды не аутентифицируют ничего: compare_digest('', '') — True,
            # и запрос без заголовков прошёл бы проверку.
            if not (
                expected_merchant_id.strip()
                and expected_secret.strip()
                and hmac.compare_digest(merchant_id, expected_merchant_id)
                and hmac.compare_digest(secret, expected_secret)
            ):
                return JSONResponse(
                    {'status': 'error', 'reason': 'unauthorized'},
                    status_code=status.HTTP_401_UNAUTHORIZED,
                )

            try:
                payload = await request.json()
            except json.JSONDecodeError:
                return JSONResponse(
                    {'status': 'error', 'reason': 'invalid_json'},
                    status_code=status.HTTP_400_BAD_REQUEST,
                )

            # Platega sends both one-off payment callbacks and recurring СБП-subscription
            # callbacks (charge + status-change) to this same endpoint. Subscription
            # payloads carry paymentMethod 6, a subscriptionId, or a SUBSCRIPTION_-prefixed
            # status — matched case-insensitively, because the live charge callback
            # arrives in camelCase while the spec examples are PascalCase.
            from app.services.platega_recurrent import is_subscription_callback

            is_subscription = is_subscription_callback(payload)

            try:
                if is_subscription:
                    # process_platega_subscription_callback self-handles errors/logging
                    # and always returns None — it is NOT a success flag like the other
                    # handlers, so the response must not be gated on its return value.
                    # Per spec, subscription callbacks always get HTTP 200 unless
                    # dispatch itself raises (caught below → 400, Platega retries).
                    await _process_payment_service_callback(
                        payment_service,
                        payload,
                        'process_platega_subscription_callback',
                    )
                    return JSONResponse({'status': 'ok'})

                success = await _process_payment_service_callback(
                    payment_service,
                    payload,
                    'process_platega_webhook',
                )
                if success:
                    return JSONResponse({'status': 'ok'})

                transaction_id = (
                    payload.get('id') or payload.get('transactionId') or payload.get('transaction_id') or 'unknown'
                )
                # Ключи (не значения) в логе: по ним видно, в какой форме пришёл
                # коллбек, если он снова не совпадёт с ожидаемой.
                logger.error(
                    'Platega webhook processing failed',
                    transaction_id=transaction_id,
                    payload_keys=sorted(payload) if isinstance(payload, dict) else None,
                )
                _alert_platega_reversal_failure(payload)
                return JSONResponse(
                    {'status': 'error', 'reason': 'not_processed'},
                    status_code=status.HTTP_400_BAD_REQUEST,
                )
            except Exception as e:
                logger.exception('Platega webhook processing error', e=e)
                _alert_platega_reversal_failure(payload)
                return JSONResponse(
                    {'status': 'error', 'reason': 'not_processed'},
                    status_code=status.HTTP_400_BAD_REQUEST,
                )

        routes_registered = True

    if settings.is_cloudpayments_configured():
        from app.services.cloudpayments_service import CloudPaymentsService

        cloudpayments_service = CloudPaymentsService()

        def _cloudpayments_signature_valid(request: Request, raw_body: bytes) -> bool:
            """Подпись уведомления верна. Без секрета — отказ, а не пропуск проверки.

            Уведомление Pay зачисляет деньги, поэтому неподписанное или подписанное
            пустым ключом не принимается ни при каких настройках: секрет могли
            стереть из админки уже после того, как маршрут смонтировался.
            """
            secret = settings.CLOUDPAYMENTS_API_SECRET or ''
            if not secret.strip():
                logger.warning('CloudPayments webhook: API secret is not configured, rejecting')
                return False
            signature = request.headers.get('X-Content-HMAC') or request.headers.get('Content-HMAC') or ''
            if not signature:
                logger.warning('CloudPayments webhook: signature header missing, rejecting')
                return False
            if not cloudpayments_service.verify_webhook_signature(raw_body, signature, secret):
                logger.warning('CloudPayments webhook: invalid signature')
                return False
            return True

        @router.options(settings.CLOUDPAYMENTS_WEBHOOK_PATH)
        async def cloudpayments_options() -> Response:
            return Response(
                status_code=status.HTTP_200_OK,
                headers={
                    'Access-Control-Allow-Origin': '*',
                    'Access-Control-Allow-Methods': 'POST, GET, OPTIONS',
                    'Access-Control-Allow-Headers': 'Content-Type, X-Content-HMAC',
                },
            )

        @router.get(settings.CLOUDPAYMENTS_WEBHOOK_PATH)
        async def cloudpayments_health() -> JSONResponse:
            return JSONResponse(
                {
                    'status': 'ok',
                    'service': 'cloudpayments_webhook',
                    'enabled': settings.is_cloudpayments_enabled(),
                }
            )

        # CloudPayments Check webhook (перед списанием)
        @router.post(settings.CLOUDPAYMENTS_WEBHOOK_PATH + '/check')
        async def cloudpayments_check_webhook(request: Request) -> JSONResponse:
            """Check webhook - вызывается перед списанием, можно отклонить платёж."""
            try:
                raw_body = await request.body()

                # Логируем для диагностики
                logger.info(
                    'CloudPayments check webhook received',
                    raw_body_count=len(raw_body),
                )

                if not _cloudpayments_signature_valid(request, raw_body):
                    return JSONResponse({'code': 13})

                form_data = await request.form()
                webhook_data = cloudpayments_service.parse_webhook_data(dict(form_data))
                code = await _process_payment_service_callback(
                    payment_service,
                    webhook_data,
                    'check_cloudpayments_payment',
                )
                logger.info(
                    'CloudPayments check webhook answered',
                    invoice_id=webhook_data.get('invoice_id'),
                    code=code,
                )
                return JSONResponse({'code': int(code)})
            except Exception as e:
                logger.exception('CloudPayments check webhook error', e=e)
                # В случае ошибки отклоняем платёж (fail-closed)
                return JSONResponse({'code': 13})

        # CloudPayments Pay webhook (успешная оплата)
        @router.post(settings.CLOUDPAYMENTS_WEBHOOK_PATH + '/pay')
        async def cloudpayments_pay_webhook(request: Request) -> JSONResponse:
            """Pay webhook - вызывается после успешной оплаты."""
            raw_body = await request.body()

            if not _cloudpayments_signature_valid(request, raw_body):
                return JSONResponse({'code': 13})

            # Парсим данные формы
            try:
                form_data = await request.form()
                webhook_data = cloudpayments_service.parse_webhook_data(dict(form_data))
            except Exception as error:
                logger.error('CloudPayments pay webhook parse error', error=error)
                return JSONResponse({'code': 13})

            # Обрабатываем платёж
            await _process_payment_service_callback(
                payment_service,
                webhook_data,
                'process_cloudpayments_pay_webhook',
            )

            return JSONResponse({'code': 0})

        # CloudPayments Fail webhook (неуспешная оплата)
        @router.post(settings.CLOUDPAYMENTS_WEBHOOK_PATH + '/fail')
        async def cloudpayments_fail_webhook(request: Request) -> JSONResponse:
            """Fail webhook - вызывается при неуспешной оплате."""
            raw_body = await request.body()

            if not _cloudpayments_signature_valid(request, raw_body):
                return JSONResponse({'code': 13})

            # Парсим данные формы
            try:
                form_data = await request.form()
                webhook_data = cloudpayments_service.parse_webhook_data(dict(form_data))
            except Exception as error:
                logger.error('CloudPayments fail webhook parse error', error=error)
                return JSONResponse({'code': 13})

            # Обрабатываем неуспешный платёж
            await _process_payment_service_callback(
                payment_service,
                webhook_data,
                'process_cloudpayments_fail_webhook',
            )

            return JSONResponse({'code': 0})

        # CloudPayments Refund webhook (возврат по оплате)
        @router.post(settings.CLOUDPAYMENTS_WEBHOOK_PATH + '/refund')
        async def cloudpayments_refund_webhook(request: Request) -> JSONResponse:
            """Refund webhook - возврат: списываем возвращённую сумму с баланса."""
            raw_body = await request.body()

            if not _cloudpayments_signature_valid(request, raw_body):
                return JSONResponse({'code': 13})

            try:
                form_data = await request.form()
                webhook_data = cloudpayments_service.parse_webhook_data(dict(form_data))
            except Exception as error:
                logger.error('CloudPayments refund webhook parse error', error=error)
                return JSONResponse({'code': 13})

            processed = await _process_payment_service_callback(
                payment_service,
                webhook_data,
                'process_cloudpayments_refund_webhook',
            )
            return JSONResponse({'code': 0 if processed else 13})

        # Универсальный endpoint для всех webhooks
        @router.post(settings.CLOUDPAYMENTS_WEBHOOK_PATH)
        async def cloudpayments_webhook(request: Request) -> JSONResponse:
            """Универсальный webhook endpoint."""
            try:
                raw_body = await request.body()

                # Логируем для диагностики
                logger.info(
                    'CloudPayments universal webhook received',
                    raw_body_count=len(raw_body),
                )

                if not _cloudpayments_signature_valid(request, raw_body):
                    return JSONResponse({'code': 13})

                # Парсим данные формы
                try:
                    form_data = await request.form()
                    webhook_data = cloudpayments_service.parse_webhook_data(dict(form_data))
                    logger.info('CloudPayments webhook parsed data', **webhook_fields(webhook_data))
                except Exception as error:
                    logger.error('CloudPayments webhook parse error', error=error)
                    # Может быть это Check уведомление - просто разрешаем
                    return JSONResponse({'code': 0})

                # Определяем тип webhook по статусу и наличию полей
                status_value = webhook_data.get('status', '')
                reason = webhook_data.get('reason')
                auth_code = webhook_data.get('auth_code')

                # Pay notification имеет Reason="Approved" или AuthCode
                # Check notification НЕ имеет этих полей
                is_pay_notification = bool(reason or auth_code)
                is_refund_notification = str(webhook_data.get('operation_type') or '').lower() == 'refund' or bool(
                    webhook_data.get('payment_transaction_id')
                )

                if is_refund_notification:
                    processed = await _process_payment_service_callback(
                        payment_service,
                        webhook_data,
                        'process_cloudpayments_refund_webhook',
                    )
                    return JSONResponse({'code': 0 if processed else 13})
                if status_value in ('Declined', 'Cancelled'):
                    # Неуспешная оплата (Fail notification)
                    await _process_payment_service_callback(
                        payment_service,
                        webhook_data,
                        'process_cloudpayments_fail_webhook',
                    )
                elif status_value in ('Completed', 'Authorized') and is_pay_notification:
                    # Успешная оплата (Pay notification) - есть Reason или AuthCode
                    logger.info(
                        'CloudPayments Pay notification',
                        webhook_data=webhook_data.get('invoice_id'),
                        reason=reason,
                        auth_code=auth_code,
                    )
                    await _process_payment_service_callback(
                        payment_service,
                        webhook_data,
                        'process_cloudpayments_pay_webhook',
                    )
                elif webhook_data.get('invoice_id'):
                    # Check приходит ДО оплаты: сверяем счёт, сумму, валюту и владельца,
                    # баланс не зачисляем.
                    code = await _process_payment_service_callback(
                        payment_service,
                        webhook_data,
                        'check_cloudpayments_payment',
                    )
                    logger.info(
                        'CloudPayments Check notification answered, NOT crediting balance',
                        status_value=status_value,
                        code=code,
                    )
                    return JSONResponse({'code': int(code)})
                else:
                    logger.info(
                        'CloudPayments notification without InvoiceId: acknowledged, NOT crediting balance',
                        status_value=status_value,
                    )

                return JSONResponse({'code': 0})
            except Exception as e:
                logger.exception('CloudPayments universal webhook error', e=e)
                return JSONResponse({'code': 13})

        routes_registered = True

    if settings.is_freekassa_configured():

        @router.options(settings.FREEKASSA_WEBHOOK_PATH)
        async def freekassa_options() -> Response:
            return Response(
                status_code=status.HTTP_200_OK,
                headers={
                    'Access-Control-Allow-Origin': '*',
                    'Access-Control-Allow-Methods': 'POST, GET, OPTIONS',
                    'Access-Control-Allow-Headers': 'Content-Type',
                },
            )

        @router.get(settings.FREEKASSA_WEBHOOK_PATH)
        async def freekassa_health() -> JSONResponse:
            return JSONResponse(
                {
                    'status': 'ok',
                    'service': 'freekassa_webhook',
                    'enabled': settings.is_freekassa_enabled(),
                }
            )

        @router.post(settings.FREEKASSA_WEBHOOK_PATH)
        async def freekassa_webhook(request: Request) -> Response:
            client_ip = yookassa_webhook_module.resolve_webhook_sender_ip(
                request.client.host if request.client else None,
                request.headers,
            )

            # Получаем данные формы
            try:
                form_data = await request.form()
            except Exception as form_error:
                logger.error('Freekassa webhook: не удалось прочитать данные формы', form_error=form_error)
                return Response('Error reading form data', status_code=status.HTTP_400_BAD_REQUEST)

            # Извлекаем параметры
            merchant_id = form_data.get('MERCHANT_ID')
            amount = form_data.get('AMOUNT')
            order_id = form_data.get('MERCHANT_ORDER_ID')
            sign = form_data.get('SIGN')
            intid = form_data.get('intid')
            cur_id = form_data.get('CUR_ID')

            if not all([merchant_id, amount, order_id, sign, intid]):
                logger.warning('Freekassa webhook: отсутствуют обязательные параметры')
                return Response('Missing parameters', status_code=status.HTTP_400_BAD_REQUEST)

            # Преобразуем типы
            try:
                merchant_id_int = int(merchant_id)
                amount_float = float(amount)
                cur_id_int = int(cur_id) if cur_id else None
            except ValueError:
                logger.warning('Freekassa webhook: неверный формат параметров')
                return Response('Invalid parameters format', status_code=status.HTTP_400_BAD_REQUEST)

            # Обрабатываем callback
            db_generator = get_db()
            try:
                db = await db_generator.__anext__()
            except StopAsyncIteration:
                return Response('DB Error', status_code=status.HTTP_500_INTERNAL_SERVER_ERROR)

            try:
                success = await payment_service.process_freekassa_webhook(
                    db,
                    merchant_id=merchant_id_int,
                    amount=amount_float,
                    order_id=order_id,
                    sign=sign,
                    intid=intid,
                    cur_id=cur_id_int,
                    client_ip=client_ip,
                )
                if success:
                    return Response('YES', status_code=status.HTTP_200_OK)

                logger.error('Freekassa webhook processing failed', order_id=order_id, intid=intid)
                return Response('Error', status_code=status.HTTP_400_BAD_REQUEST)
            except Exception as e:
                logger.exception('Freekassa webhook processing error', e=e)
                return Response('Error', status_code=status.HTTP_400_BAD_REQUEST)
            finally:
                try:
                    await db_generator.__anext__()
                except StopAsyncIteration:
                    pass

        routes_registered = True

    # KassaAI webhook
    if settings.is_kassa_ai_configured():

        @router.get(settings.KASSA_AI_WEBHOOK_PATH)
        async def kassa_ai_health() -> JSONResponse:
            return JSONResponse(
                {
                    'status': 'ok',
                    'service': 'kassa_ai_webhook',
                    'enabled': settings.is_kassa_ai_enabled(),
                }
            )

        @router.post(settings.KASSA_AI_WEBHOOK_PATH)
        async def kassa_ai_webhook(request: Request) -> Response:
            # Получаем данные формы
            try:
                form_data = await request.form()
            except Exception as form_error:
                logger.error('KassaAI webhook: не удалось прочитать данные формы', form_error=form_error)
                return Response('Error reading form data', status_code=status.HTTP_400_BAD_REQUEST)

            # Извлекаем параметры (те же что и у Freekassa)
            merchant_id = form_data.get('MERCHANT_ID')
            amount = form_data.get('AMOUNT')
            order_id = form_data.get('MERCHANT_ORDER_ID')
            sign = form_data.get('SIGN')
            intid = form_data.get('intid')
            cur_id = form_data.get('CUR_ID')

            if not all([merchant_id, amount, order_id, sign, intid]):
                logger.warning('KassaAI webhook: отсутствуют обязательные параметры')
                return Response('Missing parameters', status_code=status.HTTP_400_BAD_REQUEST)

            try:
                merchant_id_int = int(merchant_id)
                amount_float = float(amount)
                cur_id_int = int(cur_id) if cur_id else None
            except (ValueError, TypeError) as e:
                logger.error('KassaAI webhook: некорректные параметры', e=e)
                return Response('Invalid parameters', status_code=status.HTTP_400_BAD_REQUEST)

            # Обрабатываем webhook
            db_generator = get_db()
            try:
                db = await db_generator.__anext__()
            except StopAsyncIteration:
                return Response('DB Error', status_code=status.HTTP_500_INTERNAL_SERVER_ERROR)

            try:
                success = await payment_service.process_kassa_ai_webhook(
                    db,
                    merchant_id=merchant_id_int,
                    amount=amount_float,
                    order_id=order_id,
                    sign=sign,
                    intid=intid,
                    cur_id=cur_id_int,
                )
                if success:
                    return Response('YES', status_code=status.HTTP_200_OK)

                logger.error('KassaAI webhook processing failed', order_id=order_id, intid=intid)
                return Response('Error', status_code=status.HTTP_400_BAD_REQUEST)
            except Exception as e:
                logger.exception('KassaAI webhook processing error', e=e)
                return Response('Error', status_code=status.HTTP_400_BAD_REQUEST)
            finally:
                try:
                    await db_generator.__anext__()
                except StopAsyncIteration:
                    pass

        routes_registered = True

    # RioPay webhook
    if settings.is_riopay_configured():

        @router.get(settings.RIOPAY_WEBHOOK_PATH)
        async def riopay_health() -> JSONResponse:
            return JSONResponse(
                {
                    'status': 'ok',
                    'service': 'riopay_webhook',
                    'enabled': settings.is_riopay_enabled(),
                }
            )

        @router.post(settings.RIOPAY_WEBHOOK_PATH)
        async def riopay_webhook(request: Request) -> Response:
            # Получаем JSON тело
            try:
                raw_body = await request.body()
                payload = json.loads(raw_body)
            except Exception as parse_error:
                logger.error('RioPay webhook: не удалось прочитать JSON', parse_error=parse_error)
                return Response('Error reading JSON', status_code=status.HTTP_400_BAD_REQUEST)

            # Подпись из заголовка (обязательна)
            signature = request.headers.get('X-Signature') or request.headers.get('x-signature')
            if not signature:
                logger.warning('RioPay webhook: отсутствует подпись')
                return JSONResponse(
                    {'status': 'error', 'reason': 'missing_signature'},
                    status_code=status.HTTP_403_FORBIDDEN,
                )

            from app.services.riopay_service import riopay_service

            if not riopay_service.verify_webhook_signature(raw_body, signature):
                logger.warning('RioPay webhook: неверная подпись')
                return JSONResponse(
                    {'status': 'error', 'reason': 'invalid_signature'},
                    status_code=status.HTTP_403_FORBIDDEN,
                )

            # Обрабатываем webhook
            db_generator = get_db()
            try:
                db = await db_generator.__anext__()
            except StopAsyncIteration:
                return Response('DB Error', status_code=status.HTTP_500_INTERNAL_SERVER_ERROR)

            try:
                success = await payment_service.process_riopay_webhook(
                    db,
                    payload=payload,
                )
                if success:
                    return JSONResponse({'status': 'ok'}, status_code=status.HTTP_200_OK)

                logger.error(
                    'RioPay webhook processing failed',
                    order_id=payload.get('id'),
                    status=payload.get('status'),
                )
                return Response('Error', status_code=status.HTTP_400_BAD_REQUEST)
            except Exception as e:
                logger.exception('RioPay webhook processing error', e=e)
                return Response('Error', status_code=status.HTTP_400_BAD_REQUEST)
            finally:
                try:
                    await db_generator.__anext__()
                except StopAsyncIteration:
                    pass

        routes_registered = True

    # SeverPay webhook
    if settings.is_severpay_configured():

        @router.get(settings.SEVERPAY_WEBHOOK_PATH)
        async def severpay_health() -> JSONResponse:
            return JSONResponse(
                {
                    'status': 'ok',
                    'service': 'severpay_webhook',
                    'enabled': settings.is_severpay_enabled(),
                }
            )

        @router.post(settings.SEVERPAY_WEBHOOK_PATH)
        async def severpay_webhook(request: Request) -> JSONResponse:
            try:
                raw_body = await request.body()
                payload = json.loads(raw_body)
            except Exception as parse_error:
                logger.error('SeverPay webhook: failed to parse JSON', parse_error=parse_error)
                return JSONResponse({'status': False}, status_code=status.HTTP_400_BAD_REQUEST)

            from app.services.severpay_service import severpay_service

            if not severpay_service.verify_webhook_signature(raw_body):
                logger.warning('SeverPay webhook: invalid signature')
                return JSONResponse({'status': False}, status_code=status.HTTP_403_FORBIDDEN)

            try:
                success = await _process_payment_service_callback(
                    payment_service,
                    payload,
                    'process_severpay_webhook',
                )
                if not success:
                    logger.error(
                        'SeverPay webhook processing failed',
                        data=payload.get('data'),
                    )
            except Exception as e:
                logger.exception('SeverPay webhook processing error', error=e)
            # Always return 200 {"status": true} — SeverPay retries on any non-200
            return JSONResponse({'status': True}, status_code=status.HTTP_200_OK)

        routes_registered = True

    # RollyPay webhook
    if settings.is_rollypay_configured():

        @router.get(settings.ROLLYPAY_WEBHOOK_PATH)
        async def rollypay_health() -> JSONResponse:
            return JSONResponse(
                {
                    'status': 'ok',
                    'service': 'rollypay_webhook',
                    'enabled': settings.is_rollypay_enabled(),
                }
            )

        @router.post(settings.ROLLYPAY_WEBHOOK_PATH)
        async def rollypay_webhook(request: Request) -> JSONResponse:
            try:
                raw_body = await request.body()
                payload = json.loads(raw_body)
            except Exception as parse_error:
                logger.error('RollyPay webhook: failed to parse JSON', parse_error=parse_error)
                return JSONResponse({'status': False}, status_code=status.HTTP_400_BAD_REQUEST)

            # Подпись через заголовки X-Signature и X-Timestamp
            received_signature = request.headers.get('X-Signature', '')
            timestamp = request.headers.get('X-Timestamp', '')

            from app.services.rollypay_service import rollypay_service

            if not rollypay_service.verify_webhook_signature(raw_body, received_signature, timestamp):
                logger.warning('RollyPay webhook: invalid signature')
                return JSONResponse({'status': False}, status_code=status.HTTP_403_FORBIDDEN)

            if _is_reversal_event('rollypay', payload):
                return await _process_reversal_event(payment_service, payload, 'process_rollypay_webhook', 'rollypay')
            try:
                success = await _process_payment_service_callback(
                    payment_service,
                    payload,
                    'process_rollypay_webhook',
                )
                if not success:
                    logger.error(
                        'RollyPay webhook processing failed',
                        data=payload.get('payment_id'),
                    )
            except Exception as e:
                logger.exception('RollyPay webhook processing error', error=e)
            # Always return 200 — RollyPay retries on non-200 with exponential backoff
            return JSONResponse({'status': True}, status_code=status.HTTP_200_OK)

        routes_registered = True

    # Overpay webhook
    if settings.is_overpay_configured():

        @router.get(settings.OVERPAY_WEBHOOK_PATH)
        async def overpay_health() -> JSONResponse:
            return JSONResponse(
                {
                    'status': 'ok',
                    'service': 'overpay_webhook',
                    'enabled': settings.is_overpay_enabled(),
                }
            )

        @router.post(settings.OVERPAY_WEBHOOK_PATH)
        async def overpay_webhook(request: Request) -> JSONResponse:
            try:
                raw_body = await request.body()
                payload = json.loads(raw_body)
            except Exception as parse_error:
                logger.error('Overpay webhook: failed to parse JSON', parse_error=parse_error)
                return JSONResponse({'status': False}, status_code=status.HTTP_400_BAD_REQUEST)

            # Overpay uses mTLS for authentication — verify payment exists in DB
            merchant_transaction_id = payload.get('merchantTransactionId')
            if not merchant_transaction_id:
                logger.warning('Overpay webhook: missing merchantTransactionId')
                return JSONResponse({'status': False}, status_code=status.HTTP_400_BAD_REQUEST)

            # Validate that the payment exists in our DB (basic anti-spoofing)
            from app.database.crud.overpay import get_overpay_payment_by_order_id

            db_generator = get_db()
            try:
                check_db = await db_generator.__anext__()
            except StopAsyncIteration:
                return JSONResponse({'status': False}, status_code=status.HTTP_500_INTERNAL_SERVER_ERROR)

            try:
                existing = await get_overpay_payment_by_order_id(check_db, merchant_transaction_id)
                if not existing:
                    overpay_id = payload.get('id')
                    if overpay_id:
                        from app.database.crud.overpay import get_overpay_payment_by_overpay_id

                        existing = await get_overpay_payment_by_overpay_id(check_db, str(overpay_id))
                    if not existing:
                        logger.warning(
                            'Overpay webhook: payment not found in DB',
                            merchant_transaction_id=merchant_transaction_id,
                        )
                        return JSONResponse({'status': False}, status_code=status.HTTP_404_NOT_FOUND)
            finally:
                try:
                    await db_generator.__anext__()
                except StopAsyncIteration:
                    pass

            if _is_reversal_event('overpay', payload):
                return await _process_reversal_event(payment_service, payload, 'process_overpay_webhook', 'overpay')
            try:
                success = await _process_payment_service_callback(
                    payment_service,
                    payload,
                    'process_overpay_webhook',
                )
                if not success:
                    logger.error(
                        'Overpay webhook processing failed',
                        data=payload.get('id'),
                    )
            except Exception as e:
                logger.exception('Overpay webhook processing error', error=e)
            # Always return 200 — Overpay expects HTTP 200
            return JSONResponse({'status': True}, status_code=status.HTTP_200_OK)

        routes_registered = True

    # AuraPay webhook
    if settings.is_aurapay_configured():

        @router.get(settings.AURAPAY_WEBHOOK_PATH)
        async def aurapay_health() -> JSONResponse:
            return JSONResponse(
                {
                    'status': 'ok',
                    'service': 'aurapay_webhook',
                    'enabled': settings.is_aurapay_enabled(),
                }
            )

        @router.post(settings.AURAPAY_WEBHOOK_PATH)
        async def aurapay_webhook(request: Request) -> JSONResponse:
            try:
                raw_body = await request.body()
                payload = json.loads(raw_body)
            except Exception as parse_error:
                logger.error('AuraPay webhook: failed to parse JSON', parse_error=parse_error)
                return JSONResponse({'status': False}, status_code=status.HTTP_400_BAD_REQUEST)

            # Подпись через заголовок X-SIGNATURE
            received_signature = request.headers.get('X-SIGNATURE', '')

            from app.services.aurapay_service import aurapay_service

            if not aurapay_service.verify_webhook_signature(payload, received_signature):
                logger.warning('AuraPay webhook: invalid signature')
                return JSONResponse({'status': False}, status_code=status.HTTP_403_FORBIDDEN)

            try:
                success = await _process_payment_service_callback(
                    payment_service,
                    payload,
                    'process_aurapay_webhook',
                )
                if not success:
                    logger.error(
                        'AuraPay webhook processing failed',
                        data=payload.get('id'),
                    )
            except Exception as e:
                logger.exception('AuraPay webhook processing error', error=e)
            # Always return 200 — AuraPay retries on non-200 (5 attempts)
            return JSONResponse({'status': True}, status_code=status.HTTP_200_OK)

        routes_registered = True

    # Etoplatezhi webhook
    if settings.is_etoplatezhi_configured():

        @router.get(settings.ETOPLATEZHI_WEBHOOK_PATH)
        async def etoplatezhi_health() -> JSONResponse:
            return JSONResponse(
                {
                    'status': 'ok',
                    'service': 'etoplatezhi_webhook',
                    'enabled': settings.is_etoplatezhi_enabled(),
                }
            )

        @router.post(settings.ETOPLATEZHI_WEBHOOK_PATH)
        async def etoplatezhi_webhook(request: Request) -> JSONResponse:
            try:
                raw_body = await request.body()
                payload = json.loads(raw_body)
            except Exception as parse_error:
                logger.error('Etoplatezhi webhook: failed to parse JSON', parse_error=parse_error)
                return JSONResponse({'status': False}, status_code=status.HTTP_400_BAD_REQUEST)

            # Подпись внутри JSON body (поле signature)
            from app.services.etoplatezhi_service import etoplatezhi_service

            if not etoplatezhi_service.verify_callback_signature(payload):
                logger.warning('Etoplatezhi webhook: invalid signature')
                return JSONResponse({'status': False}, status_code=status.HTTP_400_BAD_REQUEST)

            if _is_reversal_event('etoplatezhi', payload):
                return await _process_reversal_event(
                    payment_service, payload, 'process_etoplatezhi_callback', 'etoplatezhi'
                )

            # ACK instantly, process in background. Under callback bursts the
            # synchronous processing made EtoPlatezhi's client time out
            # (499/408) before we responded, triggering retries. The processor
            # opens its own DB session and row-locks per payment, so concurrent
            # callbacks stay safe. EtoPlatezhi still retries on non-200/timeout.
            async def _process_etoplatezhi_bg() -> None:
                try:
                    success = await _process_payment_service_callback(
                        payment_service,
                        payload,
                        'process_etoplatezhi_callback',
                    )
                    if not success:
                        logger.error(
                            'Etoplatezhi webhook processing failed',
                            data=payload.get('payment', {}).get('id'),
                        )
                except Exception as e:
                    logger.exception('Etoplatezhi webhook processing error', error=e)

            _spawn_webhook_bg(_process_etoplatezhi_bg())
            # Always return 200 — Etoplatezhi expects 200 for valid signature
            return JSONResponse({'status': True}, status_code=status.HTTP_200_OK)

        routes_registered = True

    # Antilopay webhook
    if settings.is_antilopay_configured():

        @router.get(settings.ANTILOPAY_WEBHOOK_PATH)
        async def antilopay_health() -> JSONResponse:
            return JSONResponse(
                {
                    'status': 'ok',
                    'service': 'antilopay_webhook',
                    'enabled': settings.is_antilopay_enabled(),
                }
            )

        @router.post(settings.ANTILOPAY_WEBHOOK_PATH)
        async def antilopay_webhook(request: Request) -> JSONResponse:
            try:
                raw_body = await request.body()
                payload = json.loads(raw_body)
            except Exception as parse_error:
                logger.error('Antilopay webhook: failed to parse JSON', parse_error=parse_error)
                return JSONResponse({'status': False}, status_code=status.HTTP_400_BAD_REQUEST)

            # Подпись в заголовке X-Apay-Callback, верифицируется публичным ключом
            from app.services.antilopay_service import antilopay_service

            callback_signature = request.headers.get('X-Apay-Callback') or ''
            if not antilopay_service.verify_callback_signature(raw_body, callback_signature):
                logger.warning('Antilopay webhook: invalid signature')
                return JSONResponse({'status': False}, status_code=status.HTTP_400_BAD_REQUEST)

            if _is_reversal_event('antilopay', payload):
                return await _process_reversal_event(
                    payment_service, payload, 'process_antilopay_callback', 'antilopay'
                )
            try:
                success = await _process_payment_service_callback(
                    payment_service,
                    payload,
                    'process_antilopay_callback',
                )
                if not success:
                    logger.error(
                        'Antilopay webhook processing failed',
                        data=payload.get('payment_id'),
                    )
            except Exception as e:
                logger.exception('Antilopay webhook processing error', error=e)
            # Always return 200 — Antilopay retries every 3min for 1hr on non-200
            return JSONResponse({'status': True}, status_code=status.HTTP_200_OK)

        routes_registered = True

    # Jupiter webhook (FPGate P2P v2.1)
    if settings.is_jupiter_configured():

        @router.get(settings.JUPITER_WEBHOOK_PATH)
        async def jupiter_health() -> JSONResponse:
            return JSONResponse(
                {
                    'status': 'ok',
                    'service': 'jupiter_webhook',
                    'enabled': settings.is_jupiter_enabled(),
                }
            )

        @router.post(settings.JUPITER_WEBHOOK_PATH)
        async def jupiter_webhook(request: Request) -> JSONResponse:
            try:
                raw_body = await request.body()
                payload = json.loads(raw_body)
            except Exception as parse_error:
                logger.error('Jupiter webhook: failed to parse JSON', parse_error=parse_error)
                return JSONResponse({'status': 'error'}, status_code=status.HTTP_400_BAD_REQUEST)

            from app.services.jupiter_service import jupiter_service

            if not jupiter_service.verify_callback_signature(payload):
                logger.warning('Jupiter webhook: invalid signature')
                return JSONResponse({'status': 'error'}, status_code=status.HTTP_400_BAD_REQUEST)

            try:
                success = await _process_payment_service_callback(
                    payment_service,
                    payload,
                    'process_jupiter_callback',
                )
                if not success:
                    logger.error(
                        'Jupiter webhook processing failed',
                        transaction_id=payload.get('transaction_id'),
                    )
            except Exception as e:
                logger.exception('Jupiter webhook processing error', error=e)
            # FPGate ожидает HTTP 200 как подтверждение приёма callback
            return JSONResponse({'status': 'ok'}, status_code=status.HTTP_200_OK)

        routes_registered = True

    # Lava webhook (Lava Business)
    if settings.is_lava_configured():

        @router.get(settings.LAVA_WEBHOOK_PATH)
        async def lava_health() -> JSONResponse:
            return JSONResponse(
                {
                    'status': 'ok',
                    'service': 'lava_webhook',
                    'enabled': settings.is_lava_enabled(),
                }
            )

        @router.post(settings.LAVA_WEBHOOK_PATH)
        async def lava_webhook(request: Request) -> JSONResponse:
            try:
                raw_body = await request.body()
                payload = json.loads(raw_body)
            except Exception as parse_error:
                logger.error('Lava webhook: failed to parse JSON', parse_error=parse_error)
                return JSONResponse({'status': 'error'}, status_code=status.HTTP_400_BAD_REQUEST)

            from app.services.lava_service import lava_service

            received_signature = (request.headers.get('Authorization') or '').strip()
            if not lava_service.verify_webhook_signature(raw_body, received_signature):
                logger.warning('Lava webhook: invalid signature')
                return JSONResponse({'status': 'error'}, status_code=status.HTTP_400_BAD_REQUEST)

            # Списания по рекуррентной подписке приходят обычным инвойс-вебхуком:
            # отличаем их по префиксу нашего orderId и уводим в ветку подписок —
            # там продление подписки, а не начисление на баланс.
            from app.services.lava_recurrent import is_recurrent_order_id

            callback_method = (
                'process_lava_subscription_callback'
                if is_recurrent_order_id(payload.get('order_id'))
                else 'process_lava_callback'
            )

            try:
                success = await _process_payment_service_callback(
                    payment_service,
                    payload,
                    callback_method,
                )
                if not success:
                    logger.error(
                        'Lava webhook processing failed',
                        order_id=payload.get('order_id'),
                        invoice_id=payload.get('invoice_id'),
                        handler=callback_method,
                    )
            except Exception as e:
                logger.exception('Lava webhook processing error', error=e)
            # Lava ожидает HTTP 200 как подтверждение приёма; иначе будет повтор до 5 раз раз в 150с
            return JSONResponse({'status': 'ok'}, status_code=status.HTTP_200_OK)

        routes_registered = True

    # cisPay webhook (api.cispay.app)
    if settings.is_cispay_configured():

        @router.get(settings.CISPAY_WEBHOOK_PATH)
        async def cispay_health() -> JSONResponse:
            return JSONResponse(
                {
                    'status': 'ok',
                    'service': 'cispay_webhook',
                    'enabled': settings.is_cispay_enabled(),
                }
            )

        @router.post(settings.CISPAY_WEBHOOK_PATH)
        async def cispay_webhook(request: Request) -> JSONResponse:
            from app.services.cispay_service import cispay_service
            from app.services.payment.cispay import CisPayValidationError

            raw_body = bytearray()
            async with aclosing(request.stream()) as stream:
                async for chunk in stream:
                    raw_body.extend(chunk)
                    if len(raw_body) > 65536:
                        return JSONResponse({'status': 'error'}, status_code=413)
            if not cispay_service.verify_webhook_signature(bytes(raw_body), request.headers.get('X-Signature')):
                return JSONResponse({'status': 'error'}, status_code=400)

            def reject_constant(_value):
                raise ValueError('Invalid JSON number')

            try:
                payload = json.loads(raw_body, parse_float=str, parse_constant=reject_constant)
            except (ValueError, UnicodeDecodeError, RecursionError):
                return JSONResponse({'status': 'error'}, status_code=400)
            if not isinstance(payload, dict):
                return JSONResponse({'status': 'error'}, status_code=400)
            # Lifecycle events are not monetary transaction notifications.
            event = payload.get('event')
            event_header = request.headers.get('X-CISPay-Event')
            if event is not None and (payload.get('object') != 'subscription' or event != event_header):
                return JSONResponse({'status': 'error'}, status_code=400)
            if event is None and event_header:
                return JSONResponse({'status': 'error'}, status_code=400)
            payload['_event_header'] = event_header
            try:
                success = await _process_payment_service_callback(payment_service, payload, 'process_cispay_callback')
            except CisPayValidationError:
                return JSONResponse({'status': 'error'}, status_code=400)
            except Exception:
                logger.warning('cisPay webhook processing unavailable')
                success = False
            if not success:
                return JSONResponse({'status': 'error'}, status_code=500)
            return JSONResponse({'status': 'ok'}, status_code=200)

        routes_registered = True

    # Cashera webhook (api.cashera.cash)
    if settings.is_cashera_configured():

        @router.get(settings.CASHERA_WEBHOOK_PATH)
        async def cashera_health() -> JSONResponse:
            return JSONResponse(
                {
                    'status': 'ok',
                    'service': 'cashera_webhook',
                    'enabled': settings.is_cashera_enabled(),
                }
            )

        @router.post(settings.CASHERA_WEBHOOK_PATH)
        async def cashera_webhook(request: Request) -> JSONResponse:
            from app.services.cashera_service import cashera_service

            # Подлинность — статические заголовки X-Api-Key и X-Secret, сверка в постоянном
            # времени до разбора тела. X-Secret не логируется.
            if not cashera_service.verify_webhook(request.headers.get('X-Api-Key'), request.headers.get('X-Secret')):
                return JSONResponse({'status': 'unauthorized'}, status_code=status.HTTP_401_UNAUTHORIZED)

            try:
                payload = json.loads(await request.body())
            except Exception as parse_error:
                logger.error('Cashera webhook: failed to parse JSON', parse_error=parse_error)
                return JSONResponse({'status': 'error'}, status_code=status.HTTP_400_BAD_REQUEST)
            if not isinstance(payload, dict):
                return JSONResponse({'status': 'error'}, status_code=status.HTTP_400_BAD_REQUEST)

            try:
                success = await _process_payment_service_callback(
                    payment_service,
                    payload,
                    'process_cashera_webhook',
                )
            except Exception as e:
                logger.exception('Cashera webhook processing error', error=e)
                success = False

            if not success:
                transaction = payload.get('transaction') if isinstance(payload.get('transaction'), dict) else {}
                logger.error(
                    'Cashera webhook processing failed',
                    external_id=transaction.get('external_id'),
                    cashera_uuid=transaction.get('uuid'),
                )
                # 5xx Cashera повторит (до 3 раз, ~5 мин); 4xx — нет. Поэтому только 500.
                return JSONResponse({'status': 'error'}, status_code=status.HTTP_500_INTERNAL_SERVER_ERROR)

            return JSONResponse({'status': 'ok'}, status_code=status.HTTP_200_OK)

        routes_registered = True

    # ParityPay webhook (api.paritypay.net v2)
    if settings.is_paritypay_configured():

        @router.get(settings.PARITYPAY_WEBHOOK_PATH)
        async def paritypay_health() -> JSONResponse:
            return JSONResponse(
                {
                    'status': 'ok',
                    'service': 'paritypay_webhook',
                    'enabled': settings.is_paritypay_enabled(),
                }
            )

        @router.post(settings.PARITYPAY_WEBHOOK_PATH)
        async def paritypay_webhook(request: Request) -> JSONResponse:
            raw_body = await request.body()

            from app.services.paritypay_service import paritypay_service

            # Подпись считается по РАЗОБРАННОМУ телу: поля сортируются по ключам,
            # значения склеиваются. Разбор сохраняет исходный текст чисел, иначе
            # Python перепишет 1200 как 1200.0 и подпись не сойдётся.
            payload = paritypay_service.parse_callback_body(raw_body)
            if payload is None:
                return JSONResponse({'status': 'error'}, status_code=status.HTTP_400_BAD_REQUEST)

            if not paritypay_service.verify_callback_signature(payload, request.headers.get('X-SIGNATURE')):
                logger.warning('ParityPay webhook: invalid signature')
                return JSONResponse({'status': 'error'}, status_code=status.HTTP_400_BAD_REQUEST)

            if _is_reversal_event('paritypay', payload):
                return await _process_reversal_event(
                    payment_service, payload, 'process_paritypay_callback', 'paritypay'
                )

            # Провайдер ждёт HTTP 200 как подтверждение доставки и иначе повторяет
            # до пяти раз. Подтверждаем сразу после проверки подписи, зачисление
            # доделываем фоном: обработчик берёт свою сессию БД и блокирует строку
            # платежа, поэтому параллельные доставки безопасны.
            async def _process_paritypay_bg() -> None:
                try:
                    success = await _process_payment_service_callback(
                        payment_service,
                        payload,
                        'process_paritypay_callback',
                    )
                    if not success:
                        logger.error(
                            'ParityPay webhook processing failed',
                            order_id=payload.get('order_id'),
                            payment_id=payload.get('id'),
                            payment_status=payload.get('status'),
                        )
                except Exception as e:
                    logger.exception('ParityPay webhook processing error', error=e)

            _spawn_webhook_bg(_process_paritypay_bg())
            return JSONResponse({'status': 'ok'}, status_code=status.HTTP_200_OK)

        routes_registered = True

    # TabPay webhook (tabpay.org)
    if settings.is_tabpay_configured():

        @router.get(settings.TABPAY_WEBHOOK_PATH)
        async def tabpay_health() -> JSONResponse:
            return JSONResponse(
                {
                    'status': 'ok',
                    'service': 'tabpay_webhook',
                    'enabled': settings.is_tabpay_enabled(),
                }
            )

        @router.post(settings.TABPAY_WEBHOOK_PATH)
        async def tabpay_webhook(request: Request) -> JSONResponse:
            # Сырые байты тела: подпись считается ДО разбора JSON, потому что
            # пересобранный JSON меняет порядок ключей и пробелы.
            raw_body = await request.body()

            from app.services.tabpay_service import tabpay_service

            # X-Signature-V2 — HMAC-SHA256 от «{X-Timestamp}.{тело}»; окно
            # свежести метки закрывает переигрывание перехваченного вебхука.
            if not tabpay_service.verify_webhook_signature(
                raw_body,
                request.headers.get('X-Timestamp'),
                request.headers.get('X-Signature-V2'),
            ):
                logger.warning('TabPay webhook: invalid signature')
                return JSONResponse({'status': 'error'}, status_code=status.HTTP_400_BAD_REQUEST)

            try:
                payload = json.loads(raw_body)
            except Exception as parse_error:
                logger.error('TabPay webhook: failed to parse JSON', parse_error=parse_error)
                return JSONResponse({'status': 'error'}, status_code=status.HTTP_400_BAD_REQUEST)

            if not isinstance(payload, dict):
                logger.error('TabPay webhook: тело не является объектом JSON')
                return JSONResponse({'status': 'error'}, status_code=status.HTTP_400_BAD_REQUEST)

            # TabPay ждёт 2xx за 5 секунд, а зачисление тянет за собой транзакцию,
            # уведомления и реферальные начисления. Подтверждаем доставку сразу
            # после проверки подписи, работу доделываем фоном: обработчик берёт
            # свою сессию БД и блокирует строку платежа, поэтому параллельные
            # доставки безопасны. Потерянное фоном зачисление подхватит сверка
            # по API (SUPPORTED_AUTO_CHECK_METHODS), а drain_webhook_bg_tasks
            # не даёт задаче пропасть при остановке процесса.
            if _is_reversal_event('tabpay', payload):
                return await _process_reversal_event(payment_service, payload, 'process_tabpay_callback', 'tabpay')

            async def _process_tabpay_bg() -> None:
                try:
                    success = await _process_payment_service_callback(
                        payment_service,
                        payload,
                        'process_tabpay_callback',
                    )
                    if not success:
                        logger.error(
                            'TabPay webhook processing failed',
                            order_id=payload.get('orderId'),
                            payment_id=payload.get('id'),
                            payment_status=payload.get('status'),
                        )
                except Exception as e:
                    logger.exception('TabPay webhook processing error', error=e)

            _spawn_webhook_bg(_process_tabpay_bg())
            return JSONResponse({'status': 'ok'}, status_code=status.HTTP_200_OK)

        routes_registered = True

    # Lolzteam Market webhook (prod-api.lzt.market/invoice)
    if settings.is_lolzteam_configured():

        @router.get(settings.LOLZTEAM_WEBHOOK_PATH)
        async def lolzteam_health() -> JSONResponse:
            return JSONResponse(
                {
                    'status': 'ok',
                    'service': 'lolzteam_webhook',
                    'enabled': settings.is_lolzteam_enabled(),
                }
            )

        @router.post(settings.LOLZTEAM_WEBHOOK_PATH)
        async def lolzteam_webhook(request: Request) -> JSONResponse:
            from app.services.lolzteam_service import lolzteam_service

            if not lolzteam_service.verify_webhook_secret(request.headers.get('x-secret-key')):
                logger.warning('Lolzteam webhook: invalid x-secret-key')
                return JSONResponse({'status': 'error'}, status_code=status.HTTP_403_FORBIDDEN)

            try:
                raw_body = await request.body()
                payload = json.loads(raw_body)
            except Exception as parse_error:
                logger.error('Lolzteam webhook: failed to parse JSON', parse_error=parse_error)
                return JSONResponse({'status': 'error'}, status_code=status.HTTP_400_BAD_REQUEST)

            if not isinstance(payload, dict):
                logger.error('Lolzteam webhook: тело не является объектом JSON')
                return JSONResponse({'status': 'error'}, status_code=status.HTTP_400_BAD_REQUEST)

            async def _process_lolzteam_bg() -> None:
                try:
                    success = await _process_payment_service_callback(
                        payment_service,
                        payload,
                        'process_lolzteam_webhook',
                    )
                    if not success:
                        logger.error(
                            'Lolzteam webhook processing failed',
                            order_id=payload.get('payment_id'),
                            invoice_id=payload.get('invoice_id'),
                            payment_status=payload.get('status'),
                        )
                except Exception as e:
                    logger.exception('Lolzteam webhook processing error', error=e)

            _spawn_webhook_bg(_process_lolzteam_bg())
            return JSONResponse({'status': 'ok'}, status_code=status.HTTP_200_OK)

        routes_registered = True

    # Donut webhook (Donut P2P)
    if settings.is_donut_configured():

        @router.get(settings.DONUT_WEBHOOK_PATH)
        async def donut_health() -> JSONResponse:
            return JSONResponse(
                {
                    'status': 'ok',
                    'service': 'donut_webhook',
                    'enabled': settings.is_donut_enabled(),
                }
            )

        @router.post(settings.DONUT_WEBHOOK_PATH)
        async def donut_webhook(request: Request) -> JSONResponse:
            try:
                raw_body = await request.body()
                payload = json.loads(raw_body)
            except Exception as parse_error:
                logger.error('Donut webhook: failed to parse JSON', parse_error=parse_error)
                return JSONResponse({'status': 'error'}, status_code=status.HTTP_400_BAD_REQUEST)

            from app.services.donut_service import donut_service

            if not donut_service.verify_callback_signature(payload):
                logger.warning('Donut webhook: invalid signature')
                return JSONResponse({'status': 'error'}, status_code=status.HTTP_400_BAD_REQUEST)

            try:
                success = await _process_payment_service_callback(
                    payment_service,
                    payload,
                    'process_donut_callback',
                )
                if not success:
                    logger.error(
                        'Donut webhook processing failed',
                        transaction_id=payload.get('transaction_id'),
                    )
            except Exception as e:
                logger.exception('Donut webhook processing error', error=e)
            # Donut ожидает HTTP 200 как подтверждение приёма callback
            return JSONResponse({'status': 'ok'}, status_code=status.HTTP_200_OK)

        routes_registered = True

    if routes_registered:

        @router.get('/health/payment-webhooks')
        async def payment_webhooks_health(request: Request) -> JSONResponse:
            # Список включённых платёжек — только по ключу Web API.
            if not await has_valid_api_token(request):
                return JSONResponse({'status': 'ok'})
            return JSONResponse(
                {
                    'status': 'ok',
                    'apple_iap_enabled': settings.is_apple_iap_enabled(),
                    'tribute_enabled': settings.TRIBUTE_ENABLED,
                    'mulenpay_enabled': settings.is_mulenpay_enabled(),
                    'cryptobot_enabled': settings.is_cryptobot_enabled(),
                    'yookassa_enabled': settings.is_yookassa_enabled(),
                    'wata_enabled': settings.is_wata_enabled(),
                    'heleket_enabled': settings.is_heleket_enabled(),
                    'pal24_enabled': settings.is_pal24_enabled(),
                    'platega_enabled': settings.is_platega_enabled(),
                    'cloudpayments_enabled': settings.is_cloudpayments_enabled(),
                    'freekassa_enabled': settings.is_freekassa_enabled(),
                    'kassa_ai_enabled': settings.is_kassa_ai_enabled(),
                    'riopay_enabled': settings.is_riopay_enabled(),
                    'severpay_enabled': settings.is_severpay_enabled(),
                    'rollypay_enabled': settings.is_rollypay_enabled(),
                    'overpay_enabled': settings.is_overpay_enabled(),
                    'aurapay_enabled': settings.is_aurapay_enabled(),
                    'etoplatezhi_enabled': settings.is_etoplatezhi_enabled(),
                    'antilopay_enabled': settings.is_antilopay_enabled(),
                    'jupiter_enabled': settings.is_jupiter_enabled(),
                    'donut_enabled': settings.is_donut_enabled(),
                    'lava_enabled': settings.is_lava_enabled(),
                    'cispay_enabled': settings.is_cispay_enabled(),
                    'cashera_enabled': settings.is_cashera_enabled(),
                    'anore_enabled': settings.is_anore_enabled(),
                    'payhot_enabled': settings.is_payhot_enabled(),
                    'tabpay_enabled': settings.is_tabpay_enabled(),
                    'paritypay_enabled': settings.is_paritypay_enabled(),
                    'lolzteam_enabled': settings.is_lolzteam_enabled(),
                }
            )

    return router if routes_registered else None
