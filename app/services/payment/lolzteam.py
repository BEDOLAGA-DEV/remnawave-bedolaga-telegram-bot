"""Mixin для интеграции с Lolzteam Market Invoice API (prod-api.lzt.market/invoice)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from importlib import import_module
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.database.models import PaymentMethod, TransactionType
from app.localization.texts import get_texts
from app.services.lolzteam_service import lolzteam_service
from app.services.payment.payer_identity import account_payer_ref, build_order_id
from app.utils.payment_logger import payment_logger as logger
from app.utils.user_utils import format_referrer_info


# Маппинг статусов Lolzteam Market -> internal
LOLZTEAM_STATUS_MAP: dict[str, tuple[str, bool]] = {
    'not_paid': ('pending', False),
    'pending': ('pending', False),
    'paid': ('success', True),
    'expired': ('expired', False),
    'canceled': ('canceled', False),
    'cancelled': ('canceled', False),
}

# Статусы, из которых платёж уже не переходит.
LOLZTEAM_FINAL_STATUSES = frozenset({'canceled', 'amount_mismatch'})

# Статусы, при которых платёж ещё ожидает оплаты (ручная и фоновая сверка).
LOLZTEAM_PENDING_STATUSES = frozenset({'pending', 'not_paid', 'processing', 'created'})

LOLZTEAM_TEST_FLAG_TRUE = frozenset({'true', '1', 'yes', 'y'})


def _is_test_flag(value: Any) -> bool:
    """Толкует поле ``is_test`` из ответа/вебхука LZT."""
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in LOLZTEAM_TEST_FLAG_TRUE
    if isinstance(value, int):
        return value == 1
    return False


def _extract_amount_kopeks(payload: dict[str, Any]) -> int | None:
    """Конвертирует ``amount`` (основные единицы валюты) в целые минорные единицы (копейки/центы)."""
    raw = payload.get('amount')
    if raw is None or isinstance(raw, bool):
        return None
    try:
        dec = Decimal(str(raw).strip())
    except (InvalidOperation, ValueError, TypeError):
        return None
    if dec < 0:
        return None
    return int((dec * Decimal(100)).quantize(Decimal(1), rounding=ROUND_HALF_UP))


def _parse_unix_timestamp(value: Any) -> datetime | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        ts = int(value)
    except (TypeError, ValueError):
        return None
    if ts <= 0:
        return None
    return datetime.fromtimestamp(ts, tz=UTC)


def _merchant_matches(payload: dict[str, Any], payment: Any) -> bool:
    """Проверяет соответствие merchant_id, если он присутствует в ответе/вебхуке."""
    raw_merchant = payload.get('merchant_id')
    if raw_merchant is None or str(raw_merchant).strip() == '':
        return True
    expected = (getattr(payment, 'merchant_id', None) or str(settings.LOLZTEAM_MERCHANT_ID or '')).strip()
    if not expected:
        return True
    return str(raw_merchant).strip() == expected


def _currency_matches(payload: dict[str, Any], payment: Any) -> bool:
    """Проверяет соответствие валюты, если она присутствует в ответе/вебхуке."""
    raw_currency = payload.get('currency')
    if raw_currency is None or str(raw_currency).strip() == '':
        return True
    expected = (getattr(payment, 'currency', None) or settings.get_lolzteam_currency()).strip().upper()
    return str(raw_currency).strip().upper() == expected


class LolzteamPaymentMixin:
    """Mixin для работы с платежами Lolzteam Market."""

    async def create_lolzteam_payment(
        self,
        db: AsyncSession,
        *,
        user_id: int | None,
        amount_kopeks: int,
        description: str = 'Пополнение баланса',
        language: str = 'ru',
        return_url: str | None = None,
    ) -> dict[str, Any] | None:
        """Создаёт инвойс в Lolzteam Market и возвращает ссылку на оплату."""
        if not settings.is_lolzteam_enabled():
            logger.error('Lolzteam не настроен')
            return None

        min_amount = settings.LOLZTEAM_MIN_AMOUNT_KOPEKS
        max_amount = settings.LOLZTEAM_MAX_AMOUNT_KOPEKS

        if amount_kopeks < min_amount:
            logger.warning('Lolzteam: сумма меньше минимальной', amount_kopeks=amount_kopeks, min_kopeks=min_amount)
            return None

        if amount_kopeks > max_amount:
            logger.warning('Lolzteam: сумма больше максимальной', amount_kopeks=amount_kopeks, max_kopeks=max_amount)
            return None

        payment_module = import_module('app.services.payment_service')
        user = await payment_module.get_user_by_id(db, user_id) if user_id is not None else None
        payer_ref = account_payer_ref(user, user_id)

        order_id, _ = build_order_id('lzt', payer_ref)
        currency_api = settings.get_lolzteam_currency()
        currency_db = currency_api.upper()
        amount_units = amount_kopeks / 100

        url_success = return_url or settings.get_lolzteam_return_url() or 'https://lzt.market/'
        url_callback = settings.get_lolzteam_callback_url()

        metadata = {
            'user_id': user_id,
            'amount_kopeks': amount_kopeks,
            'currency': currency_db,
            'description': description,
            'language': language,
            'type': 'balance_topup',
        }

        try:
            invoice = await lolzteam_service.create_invoice_reconciled(
                payment_id=order_id,
                amount_kopeks=amount_kopeks,
                currency=currency_api,
                comment=description[:255] if description else 'Пополнение баланса',
                url_success=url_success,
                url_callback=url_callback,
                lifetime=settings.LOLZTEAM_INVOICE_LIFETIME,
                additional_data={'order_id': order_id, 'user_id': user_id},
                is_test=bool(settings.LOLZTEAM_IS_TEST),
            )

            lzt_invoice_id = invoice.get('invoice_id')
            payment_url = invoice.get('url')
            expires_at = _parse_unix_timestamp(invoice.get('expires_at')) or (
                datetime.now(UTC) + timedelta(seconds=settings.LOLZTEAM_INVOICE_LIFETIME)
            )
            merchant_id = str(invoice.get('merchant_id') or settings.LOLZTEAM_MERCHANT_ID or '').strip() or None
            is_test = _is_test_flag(invoice.get('is_test')) or bool(settings.LOLZTEAM_IS_TEST)

            lolzteam_crud = import_module('app.database.crud.lolzteam')
            local_payment = await lolzteam_crud.create_lolzteam_payment(
                db=db,
                user_id=user_id,
                order_id=order_id,
                amount_kopeks=amount_kopeks,
                currency=currency_db,
                description=description,
                payment_url=payment_url,
                lzt_invoice_id=str(lzt_invoice_id) if lzt_invoice_id is not None else None,
                merchant_id=merchant_id,
                is_test=is_test,
                expires_at=expires_at,
                metadata_json=metadata,
            )

            logger.info(
                'Lolzteam: создан инвойс',
                order_id=order_id,
                lzt_invoice_id=lzt_invoice_id,
                user_id=user_id,
                amount=amount_units,
                currency=currency_db,
            )

            return {
                'order_id': order_id,
                'invoice_id': str(lzt_invoice_id) if lzt_invoice_id is not None else None,
                'payment_id': str(lzt_invoice_id) if lzt_invoice_id is not None else None,
                'amount_kopeks': amount_kopeks,
                'amount_rubles': amount_units,
                'currency': currency_db,
                'payment_url': payment_url,
                'expires_at': expires_at.isoformat(),
                'local_payment_id': local_payment.id,
            }
        except Exception as e:
            logger.exception('Lolzteam: ошибка создания платежа', error=e)
            return None

    async def process_lolzteam_webhook(
        self,
        db: AsyncSession,
        payload: dict[str, Any],
    ) -> bool:
        """Обрабатывает webhook от Lolzteam Market (``x-secret-key`` проверен в webserver)."""
        try:
            our_order_id = str(payload.get('payment_id') or '').strip()
            raw_invoice_id = payload.get('invoice_id')
            lzt_invoice_id = str(raw_invoice_id).strip() if raw_invoice_id is not None else ''
            lzt_status = str(payload.get('status') or '').strip().lower()

            if (not our_order_id and not lzt_invoice_id) or not lzt_status:
                logger.warning('Lolzteam webhook: отсутствуют обязательные поля', payload=payload)
                return False

            lolzteam_crud = import_module('app.database.crud.lolzteam')
            payment = None
            if our_order_id:
                payment = await lolzteam_crud.get_lolzteam_payment_by_order_id(db, our_order_id)
            if not payment and lzt_invoice_id:
                payment = await lolzteam_crud.get_lolzteam_payment_by_invoice_id(db, lzt_invoice_id)

            if not payment:
                logger.warning(
                    'Lolzteam webhook: платёж не найден',
                    order_id=our_order_id,
                    invoice_id=lzt_invoice_id,
                )
                return True

            event_key = f'{lzt_invoice_id or payment.order_id}:{lzt_status}'
            if lolzteam_crud.is_lolzteam_event_processed(payment, event_key):
                logger.info('Lolzteam webhook: событие уже обработано', order_id=payment.order_id, event_key=event_key)
                return True

            locked = await lolzteam_crud.get_lolzteam_payment_by_id_for_update(db, payment.id)
            if not locked:
                logger.error('Lolzteam: не удалось заблокировать платёж', payment_id=payment.id)
                return False
            payment = locked

            if lolzteam_crud.is_lolzteam_event_processed(payment, event_key):
                logger.info('Lolzteam webhook: событие уже обработано (под блокировкой)', event_key=event_key)
                return True

            if not _merchant_matches(payload, payment):
                logger.error(
                    'Lolzteam webhook: несовпадение merchant_id',
                    order_id=payment.order_id,
                    expected=payment.merchant_id,
                    received=payload.get('merchant_id'),
                )
                return False

            if lzt_status not in LOLZTEAM_STATUS_MAP:
                logger.warning('Lolzteam webhook: неизвестный статус', order_id=payment.order_id, status=lzt_status)
                return True

            if payment.status in LOLZTEAM_FINAL_STATUSES:
                logger.warning(
                    'Lolzteam webhook: платёж в окончательном статусе, событие игнорируется',
                    order_id=payment.order_id,
                    current_status=payment.status,
                    incoming_status=lzt_status,
                )
                lolzteam_crud.remember_lolzteam_event(payment, event_key)
                await db.commit()
                return True

            internal_status, is_paid = LOLZTEAM_STATUS_MAP[lzt_status]
            payer_user_id = str(payload['payer_user_id']) if payload.get('payer_user_id') else None

            callback_payload = {
                'invoice_id': raw_invoice_id,
                'merchant_id': payload.get('merchant_id'),
                'payment_id': our_order_id,
                'amount': payload.get('amount'),
                'currency': payload.get('currency'),
                'status': lzt_status,
                'is_test': payload.get('is_test'),
                'payer_user_id': payload.get('payer_user_id'),
                'paid_date': payload.get('paid_date'),
            }

            if _is_test_flag(payload.get('is_test')) or getattr(payment, 'is_test', False):
                logger.info(
                    'Lolzteam webhook: тестовый платёж, баланс не зачисляется',
                    order_id=payment.order_id,
                    invoice_id=lzt_invoice_id,
                    status=lzt_status,
                )
                payment.is_test = True
                lolzteam_crud.remember_lolzteam_event(payment, event_key)
                await lolzteam_crud.update_lolzteam_payment_status(
                    db=db,
                    payment=payment,
                    status=internal_status,
                    is_paid=None,
                    lzt_invoice_id=lzt_invoice_id or None,
                    payer_user_id=payer_user_id,
                    callback_payload=callback_payload,
                )
                return True

            if is_paid:
                return await self._apply_lolzteam_success(
                    db,
                    payment=payment,
                    payload=payload,
                    event_key=event_key,
                    lzt_invoice_id=lzt_invoice_id or None,
                    payer_user_id=payer_user_id,
                    callback_payload=callback_payload,
                )

            lolzteam_crud.remember_lolzteam_event(payment, event_key)
            await lolzteam_crud.update_lolzteam_payment_status(
                db=db,
                payment=payment,
                status=internal_status,
                is_paid=None,
                lzt_invoice_id=lzt_invoice_id or None,
                payer_user_id=payer_user_id,
                callback_payload=callback_payload,
            )
            return True
        except Exception as e:
            logger.exception('Lolzteam webhook: ошибка обработки', error=e)
            return False

    async def _apply_lolzteam_success(
        self,
        db: AsyncSession,
        *,
        payment: Any,
        payload: dict[str, Any],
        event_key: str,
        lzt_invoice_id: str | None,
        payer_user_id: str | None,
        callback_payload: dict[str, Any],
    ) -> bool:
        """Сверяет сумму/валюту и зачисляет оплату. Блокировка строки уже взята."""
        lolzteam_crud = import_module('app.database.crud.lolzteam')

        if not _currency_matches(payload, payment):
            logger.error(
                'Lolzteam currency mismatch',
                expected_currency=payment.currency,
                received_currency=payload.get('currency'),
                order_id=payment.order_id,
            )
            lolzteam_crud.remember_lolzteam_event(payment, event_key)
            await lolzteam_crud.update_lolzteam_payment_status(
                db=db,
                payment=payment,
                status='amount_mismatch',
                is_paid=False,
                callback_payload=callback_payload,
            )
            return False

        received_kopeks = _extract_amount_kopeks(payload)
        if received_kopeks is None:
            logger.error(
                'Lolzteam webhook: paid без разбираемого amount, зачисление отменено',
                order_id=payment.order_id,
                received=payload.get('amount'),
            )
            return False

        if received_kopeks != payment.amount_kopeks:
            logger.error(
                'Lolzteam amount mismatch',
                expected_kopeks=payment.amount_kopeks,
                received_kopeks=received_kopeks,
                order_id=payment.order_id,
            )
            lolzteam_crud.remember_lolzteam_event(payment, event_key)
            await lolzteam_crud.update_lolzteam_payment_status(
                db=db,
                payment=payment,
                status='amount_mismatch',
                is_paid=False,
                callback_payload=callback_payload,
            )
            return False

        if payment.is_paid:
            logger.info('Lolzteam webhook: платёж уже оплачен', order_id=payment.order_id)
            lolzteam_crud.remember_lolzteam_event(payment, event_key)
            await db.commit()
            return True

        payment.status = 'success'
        payment.is_paid = True
        payment.paid_at = _parse_unix_timestamp(payload.get('paid_date')) or datetime.now(UTC)
        if lzt_invoice_id:
            payment.lzt_invoice_id = lzt_invoice_id
        if payer_user_id:
            payment.payer_user_id = payer_user_id
        payment.callback_payload = callback_payload
        payment.updated_at = datetime.now(UTC)
        lolzteam_crud.remember_lolzteam_event(payment, event_key)
        await db.flush()

        return await self._finalize_lolzteam_payment(db, payment, trigger='webhook')

    async def _finalize_lolzteam_payment(
        self,
        db: AsyncSession,
        payment: Any,
        *,
        trigger: str,
    ) -> bool:
        """Создаёт транзакцию, начисляет баланс и отправляет уведомления. FOR UPDATE уже взят."""
        payment_module = import_module('app.services.payment_service')
        lolzteam_crud = import_module('app.database.crud.lolzteam')

        if getattr(payment, 'is_test', False):
            logger.warning(
                'Lolzteam: тестовый платёж, баланс не зачисляется', order_id=payment.order_id, trigger=trigger
            )
            return True

        if payment.transaction_id:
            logger.info(
                'Lolzteam платёж уже связан с транзакцией',
                order_id=payment.order_id,
                transaction_id=payment.transaction_id,
                trigger=trigger,
            )
            return True

        metadata = dict(getattr(payment, 'metadata_json', {}) or {})

        from app.services.payment.common import try_fulfill_guest_purchase

        guest_result = await try_fulfill_guest_purchase(
            db,
            metadata=metadata,
            payment_amount_kopeks=payment.amount_kopeks,
            provider_payment_id=payment.order_id,
            provider_name='lolzteam',
        )
        if guest_result is not None:
            return True

        if not payment.is_paid:
            payment.status = 'success'
            payment.is_paid = True
            payment.paid_at = datetime.now(UTC)
            payment.updated_at = datetime.now(UTC)

        balance_already_credited = bool(metadata.get('balance_credited'))

        user = await payment_module.get_user_by_id(db, payment.user_id)
        if not user:
            logger.error('Пользователь не найден для Lolzteam', user_id=payment.user_id)
            return False

        await db.refresh(user, attribute_names=['promo_group', 'user_promo_groups'])
        for user_promo_group in getattr(user, 'user_promo_groups', []):
            await db.refresh(user_promo_group, attribute_names=['promo_group'])

        promo_group = user.get_primary_promo_group()
        subscription = getattr(user, 'subscription', None)
        referrer_info = format_referrer_info(user)

        transaction_external_id = payment.order_id

        existing_transaction = None
        if transaction_external_id:
            existing_transaction = await payment_module.get_transaction_by_external_id(
                db,
                transaction_external_id,
                PaymentMethod.LOLZTEAM,
            )

        display_name = settings.get_lolzteam_display_name()
        description = f'Пополнение через {display_name}'

        transaction = existing_transaction
        created_transaction = False

        if not transaction:
            transaction = await payment_module.create_transaction(
                db,
                user_id=payment.user_id,
                type=TransactionType.DEPOSIT,
                amount_kopeks=payment.amount_kopeks,
                description=description,
                payment_method=PaymentMethod.LOLZTEAM,
                external_id=transaction_external_id,
                is_completed=True,
                created_at=getattr(payment, 'created_at', None),
                commit=False,
            )
            created_transaction = True

        await lolzteam_crud.link_lolzteam_payment_to_transaction(db, payment=payment, transaction_id=transaction.id)

        should_credit_balance = created_transaction or not balance_already_credited
        if not should_credit_balance:
            logger.info('Lolzteam платёж уже зачислил баланс ранее', order_id=payment.order_id)
            return True

        from app.database.crud.user import lock_user_for_update

        user = await lock_user_for_update(db, user)

        old_balance = user.balance_kopeks
        was_first_topup = not user.has_made_first_topup

        user.balance_kopeks += payment.amount_kopeks
        user.updated_at = datetime.now(UTC)
        await db.commit()
        await db.refresh(user)

        from app.database.crud.transaction import emit_transaction_side_effects

        await emit_transaction_side_effects(
            db,
            transaction,
            amount_kopeks=payment.amount_kopeks,
            user_id=payment.user_id,
            type=TransactionType.DEPOSIT,
            payment_method=PaymentMethod.LOLZTEAM,
            external_id=transaction_external_id,
        )

        topup_status = '\U0001f195 Первое пополнение' if was_first_topup else '\U0001f504 Пополнение'

        try:
            from app.services.referral_service import process_referral_topup

            await process_referral_topup(
                db,
                user.id,
                payment.amount_kopeks,
                getattr(self, 'bot', None),
                source_transaction_id=transaction.id,
                is_test_payment=bool(getattr(payment, 'is_test', False)),
            )
        except Exception as error:
            logger.error('Ошибка обработки реферального пополнения Lolzteam', error=error)

        if was_first_topup and not user.has_made_first_topup and not user.referred_by_id:
            user.has_made_first_topup = True
            await db.commit()
            await db.refresh(user)

        if getattr(self, 'bot', None):
            try:
                from app.services.admin_notification_service import AdminNotificationService

                notification_service = AdminNotificationService(self.bot)
                await notification_service.send_balance_topup_notification(
                    user,
                    transaction,
                    old_balance,
                    topup_status=topup_status,
                    referrer_info=referrer_info,
                    subscription=subscription,
                    promo_group=promo_group,
                    db=db,
                )
            except Exception as error:
                logger.error('Ошибка отправки админ уведомления Lolzteam', error=error)

        if getattr(self, 'bot', None) and user.telegram_id and settings.is_notifications_enabled():
            try:
                keyboard = await self.build_topup_success_keyboard(user)
                await self.bot.send_message(
                    user.telegram_id,
                    (
                        get_texts(getattr(user, 'language', None) or settings.DEFAULT_LANGUAGE)
                        .t('PAYMENT_NOTICE_000')
                        .format(v0=settings.format_price(payment.amount_kopeks), v1=display_name, v2=transaction.id)
                    ),
                    parse_mode='HTML',
                    reply_markup=keyboard,
                )
            except Exception as error:
                logger.error('Ошибка отправки уведомления пользователю Lolzteam', error=error)

        try:
            from app.services.payment.common import send_cart_notification_after_topup

            await send_cart_notification_after_topup(user, payment.amount_kopeks, db, getattr(self, 'bot', None))
        except Exception as error:
            logger.error(
                'Ошибка при работе с сохраненной корзиной для пользователя',
                user_id=payment.user_id,
                error=error,
                exc_info=True,
            )

        metadata['balance_change'] = {
            'old_balance': old_balance,
            'new_balance': user.balance_kopeks,
            'credited_at': datetime.now(UTC).isoformat(),
        }
        metadata['balance_credited'] = True
        payment.metadata_json = metadata
        await db.commit()

        logger.info(
            'Обработан Lolzteam платёж',
            order_id=payment.order_id,
            user_id=payment.user_id,
            trigger=trigger,
        )
        return True

    async def get_lolzteam_payment_status(
        self,
        db: AsyncSession,
        local_payment_id: int,
    ) -> dict[str, Any] | None:
        """Проверяет статус платежа по локальному ID (используется кнопкой «Проверить оплату»)."""
        lolzteam_crud = import_module('app.database.crud.lolzteam')
        payment = await lolzteam_crud.get_lolzteam_payment_by_id(db, local_payment_id)
        if not payment:
            return None
        return await self.check_lolzteam_payment_status(db, payment.order_id)

    async def check_lolzteam_payment_status(
        self,
        db: AsyncSession,
        order_id: str,
    ) -> dict[str, Any] | None:
        """Проверяет статус инвойса через GET /invoice и синхронизирует БД."""
        try:
            lolzteam_crud = import_module('app.database.crud.lolzteam')
            payment = await lolzteam_crud.get_lolzteam_payment_by_order_id(db, order_id)
            if not payment:
                logger.warning('Lolzteam payment not found', order_id=order_id)
                return None

            if payment.is_paid:
                return {'payment': payment, 'status': payment.status, 'is_paid': True}

            if payment.status in LOLZTEAM_FINAL_STATUSES:
                return {'payment': payment, 'status': payment.status, 'is_paid': False}

            try:
                status_data = await lolzteam_service.get_invoice(
                    invoice_id=payment.lzt_invoice_id,
                    payment_id=payment.order_id,
                )
            except Exception as e:
                logger.error('Error checking Lolzteam payment status via API', error=e)
                return {'payment': payment, 'status': payment.status or 'pending', 'is_paid': payment.is_paid}

            if not status_data:
                logger.warning('Lolzteam API check: инвойс не найден на стороне провайдера', order_id=payment.order_id)
                return {'payment': payment, 'status': payment.status or 'pending', 'is_paid': False}

            lzt_status = str(status_data.get('status') or '').strip().lower()
            internal_status, is_paid = LOLZTEAM_STATUS_MAP.get(lzt_status, ('pending', False))

            # Если инвойс истёк по expires_at и не оплачен — помечаем expired
            expires_at = _parse_unix_timestamp(status_data.get('expires_at')) or payment.expires_at
            if not is_paid and internal_status == 'pending' and expires_at and datetime.now(UTC) > expires_at:
                internal_status = 'expired'

            if not is_paid:
                if internal_status != payment.status:
                    payment = await lolzteam_crud.update_lolzteam_payment_status(
                        db=db,
                        payment=payment,
                        status=internal_status,
                    )
                return {'payment': payment, 'status': payment.status or 'pending', 'is_paid': False}

            if _is_test_flag(status_data.get('is_test')) or payment.is_test:
                logger.info('Lolzteam API check: тестовый платёж, баланс не зачисляется', order_id=payment.order_id)
                if not payment.is_test or internal_status != payment.status:
                    payment.is_test = True
                    payment = await lolzteam_crud.update_lolzteam_payment_status(
                        db=db,
                        payment=payment,
                        status=internal_status,
                    )
                return {'payment': payment, 'status': payment.status or 'pending', 'is_paid': False}

            if not _merchant_matches(status_data, payment):
                logger.error('Lolzteam API check: merchant_id mismatch', order_id=payment.order_id)
                return {'payment': payment, 'status': payment.status or 'pending', 'is_paid': False}

            if not _currency_matches(status_data, payment):
                logger.error(
                    'Lolzteam currency mismatch (API check)',
                    expected_currency=payment.currency,
                    received_currency=status_data.get('currency'),
                    order_id=payment.order_id,
                )
                await lolzteam_crud.update_lolzteam_payment_status(
                    db=db,
                    payment=payment,
                    status='amount_mismatch',
                    is_paid=False,
                    callback_payload={'check_source': 'api', 'lolzteam_status_data': status_data},
                )
                return {'payment': payment, 'status': 'amount_mismatch', 'is_paid': False}

            received_kopeks = _extract_amount_kopeks(status_data)
            if received_kopeks is None:
                logger.error('Lolzteam API check: paid без amount, зачисление отменено', order_id=order_id)
                return {'payment': payment, 'status': payment.status or 'pending', 'is_paid': False}

            if received_kopeks != payment.amount_kopeks:
                logger.error(
                    'Lolzteam amount mismatch (API check)',
                    expected_kopeks=payment.amount_kopeks,
                    received_kopeks=received_kopeks,
                    order_id=payment.order_id,
                )
                await lolzteam_crud.update_lolzteam_payment_status(
                    db=db,
                    payment=payment,
                    status='amount_mismatch',
                    is_paid=False,
                    callback_payload={'check_source': 'api', 'lolzteam_status_data': status_data},
                )
                return {'payment': payment, 'status': 'amount_mismatch', 'is_paid': False}

            locked = await lolzteam_crud.get_lolzteam_payment_by_id_for_update(db, payment.id)
            if not locked:
                logger.error('Lolzteam: не удалось заблокировать платёж', payment_id=payment.id)
                return None
            payment = locked

            if payment.is_paid:
                logger.info('Lolzteam платёж уже обработан (api_check)', order_id=payment.order_id)
                return {'payment': payment, 'status': 'success', 'is_paid': True}

            logger.info('Lolzteam payment confirmed via API', order_id=payment.order_id)

            payment.status = 'success'
            payment.is_paid = True
            payment.paid_at = _parse_unix_timestamp(status_data.get('paid_date')) or datetime.now(UTC)
            payment.callback_payload = {'check_source': 'api', 'lolzteam_status_data': status_data}
            payment.updated_at = datetime.now(UTC)
            if status_data.get('invoice_id') is not None:
                payment.lzt_invoice_id = str(status_data['invoice_id'])
            if status_data.get('payer_user_id'):
                payment.payer_user_id = str(status_data['payer_user_id'])
            event_id = payment.lzt_invoice_id or payment.order_id
            lolzteam_crud.remember_lolzteam_event(payment, f'{event_id}:{lzt_status}')
            await db.flush()

            await self._finalize_lolzteam_payment(db, payment, trigger='api_check')

            return {'payment': payment, 'status': payment.status or 'pending', 'is_paid': payment.is_paid}
        except Exception as e:
            logger.exception('Lolzteam: ошибка проверки статуса', error=e)
            return None
