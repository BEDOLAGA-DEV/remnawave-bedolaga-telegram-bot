"""Mixin для интеграции с RioPay (api.riopay.online)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.database.crud.riopay import (
    create_riopay_payment as crud_create_riopay_payment,
    get_riopay_payment_by_id_for_update,
    get_riopay_payment_by_order_id,
    get_riopay_payment_by_riopay_order_id,
    update_riopay_payment_status,
)
from app.database.crud.transaction import create_transaction
from app.database.crud.user import get_user_by_id
from app.database.models import PaymentMethod, TransactionType, User as UserModel
from app.localization.texts import get_texts
from app.services.riopay_service import riopay_service
from app.utils.payment_logger import payment_logger as logger
from app.utils.user_utils import format_referrer_info


# Маппинг статусов RioPay → internal
RIOPAY_STATUS_MAP = {
    'COMPLETED': ('success', True),
    'CANCELED': ('canceled', False),
    'FAILED': ('failed', False),
    'EXPIRED': ('expired', False),
    'CREATED': ('pending', False),
    'PENDING': ('pending', False),
}


class RioPayPaymentMixin:
    """Mixin для работы с платежами RioPay."""

    async def create_riopay_payment(
        self,
        db: AsyncSession,
        *,
        user_id: int | None,
        amount_kopeks: int,
        description: str = 'Пополнение баланса',
        email: str | None = None,
        language: str = 'ru',
        success_url: str | None = None,
        fail_url: str | None = None,
    ) -> dict[str, Any] | None:
        """
        Создает платеж RioPay.

        Returns:
            Словарь с данными платежа или None при ошибке
        """
        if not settings.is_riopay_enabled():
            logger.error('RioPay не настроен')
            return None

        # Валидация лимитов
        if amount_kopeks < settings.RIOPAY_MIN_AMOUNT_KOPEKS:
            logger.warning(
                'RioPay: сумма меньше минимальной',
                amount_kopeks=amount_kopeks,
                RIOPAY_MIN_AMOUNT_KOPEKS=settings.RIOPAY_MIN_AMOUNT_KOPEKS,
            )
            return None

        if amount_kopeks > settings.RIOPAY_MAX_AMOUNT_KOPEKS:
            logger.warning(
                'RioPay: сумма больше максимальной',
                amount_kopeks=amount_kopeks,
                RIOPAY_MAX_AMOUNT_KOPEKS=settings.RIOPAY_MAX_AMOUNT_KOPEKS,
            )
            return None

        # Получаем telegram_id пользователя для order_id
        if user_id is not None:
            user = await get_user_by_id(db, user_id)
            tg_id = user.telegram_id if user else user_id
        else:
            tg_id = 'guest'

        # Генерируем уникальный order_id с telegram_id для удобного поиска
        order_id = f'rp{tg_id}_{uuid.uuid4().hex[:6]}'
        amount_rubles = amount_kopeks / 100

        # Срок действия платежа (1 час по умолчанию)
        expires_at = datetime.now(UTC) + timedelta(hours=1)

        # Метаданные
        metadata = {
            'user_id': user_id,
            'amount_kopeks': amount_kopeks,
            'description': description,
            'language': language,
            'type': 'balance_topup',
        }

        try:
            # Используем API для создания заказа
            result = await riopay_service.create_order(
                amount=amount_rubles,
                external_id=order_id,
                purpose=description,
                success_url=success_url or settings.RIOPAY_SUCCESS_URL,
            )

            payment_url = result.get('paymentLink')
            riopay_order_id = result.get('id')

            if not payment_url:
                logger.error('RioPay API не вернул URL платежа', result=result)
                return None

            logger.info(
                'RioPay API: создан заказ', order_id=order_id, riopay_order_id=riopay_order_id, payment_url=payment_url
            )

            # Сохраняем в БД
            local_payment = await crud_create_riopay_payment(
                db=db,
                user_id=user_id,
                order_id=order_id,
                amount_kopeks=amount_kopeks,
                currency=settings.RIOPAY_CURRENCY,
                description=description,
                payment_url=payment_url,
                riopay_order_id=riopay_order_id,
                payment_method=result.get('paymentType'),
                expires_at=expires_at,
                metadata_json=metadata,
            )

            logger.info(
                'RioPay: создан платеж',
                order_id=order_id,
                user_id=user_id,
                amount_rubles=amount_rubles,
                currency=settings.RIOPAY_CURRENCY,
            )

            return {
                'order_id': order_id,
                'riopay_order_id': riopay_order_id,
                'amount_kopeks': amount_kopeks,
                'amount_rubles': amount_rubles,
                'currency': settings.RIOPAY_CURRENCY,
                'payment_url': payment_url,
                'expires_at': expires_at.isoformat(),
                'local_payment_id': local_payment.id,
            }

        except Exception as e:
            logger.exception('RioPay: ошибка создания платежа', e=e)
            return None

    async def process_riopay_webhook(
        self,
        db: AsyncSession,
        *,
        payload: dict[str, Any],
    ) -> bool:
        """
        Обрабатывает webhook от RioPay.

        Подпись проверяется в webserver/payments.py до вызова этого метода.

        Args:
            db: Сессия БД
            payload: JSON тело webhook

        Returns:
            True если платеж успешно обработан
        """
        try:
            # Извлекаем данные из payload
            riopay_order_id = payload.get('id')
            external_id = payload.get('externalId')
            riopay_status = payload.get('status')
            amount = payload.get('amount')

            if not riopay_order_id or not riopay_status:
                logger.warning('RioPay webhook: отсутствуют обязательные поля', payload=payload)
                return False

            # Ищем платеж по external_id (наш order_id) или riopay_order_id
            payment = None
            if external_id:
                payment = await get_riopay_payment_by_order_id(db, external_id)
            if not payment and riopay_order_id:
                payment = await get_riopay_payment_by_riopay_order_id(db, riopay_order_id)

            if not payment:
                logger.warning(
                    'RioPay webhook: платеж не найден',
                    external_id=external_id,
                    riopay_order_id=riopay_order_id,
                )
                return False

            # Lock payment row immediately to prevent concurrent webhook processing (TOCTOU race)
            locked = await get_riopay_payment_by_id_for_update(db, payment.id)
            if not locked:
                logger.error('RioPay: не удалось заблокировать платёж', payment_id=payment.id)
                return False
            payment = locked

            # Re-check is_paid from the locked row
            if payment.is_paid:
                logger.info('RioPay webhook: платеж уже обработан', order_id=payment.order_id)
                return True

            # Маппинг статуса
            status_info = RIOPAY_STATUS_MAP.get(riopay_status, ('pending', False))
            internal_status, is_paid = status_info

            callback_payload = {
                'riopay_order_id': riopay_order_id,
                'external_id': external_id,
                'status': riopay_status,
                'amount': amount,
                'payment_type': payload.get('paymentType'),
                'included_fee': payload.get('includedFee'),
            }

            # Проверка суммы ДО обновления статуса
            if is_paid and amount is not None:
                expected = payment.amount_kopeks / 100
                if abs(float(amount) - expected) > 0.01:
                    logger.error(
                        'RioPay amount mismatch',
                        expected=expected,
                        received=amount,
                        order_id=payment.order_id,
                    )
                    await update_riopay_payment_status(
                        db=db,
                        payment=payment,
                        status='amount_mismatch',
                        is_paid=False,
                        riopay_order_id=riopay_order_id,
                        payment_method=payload.get('paymentType'),
                        callback_payload=callback_payload,
                    )
                    return False

            if is_paid:
                # Inline field updates — NO intermediate commit that would release FOR UPDATE lock
                payment.status = internal_status
                payment.is_paid = True
                payment.paid_at = datetime.now(UTC)
                payment.updated_at = datetime.now(UTC)
                if riopay_order_id:
                    payment.riopay_order_id = riopay_order_id
                if payload.get('paymentType') is not None:
                    payment.payment_method = payload.get('paymentType')
                payment.callback_payload = callback_payload
                await db.flush()

                return await self._finalize_riopay_payment(
                    db, payment, riopay_order_id=riopay_order_id, trigger='webhook'
                )

            # Non-success status — safe to use update with commit
            await update_riopay_payment_status(
                db=db,
                payment=payment,
                status=internal_status,
                is_paid=False,
                riopay_order_id=riopay_order_id,
                payment_method=payload.get('paymentType'),
                callback_payload=callback_payload,
            )
            return True

        except Exception as e:
            logger.exception('RioPay webhook: ошибка обработки', e=e)
            return False

    async def _finalize_riopay_payment(
        self,
        db: AsyncSession,
        payment: Any,
        *,
        riopay_order_id: str | None,
        trigger: str,
    ) -> bool:
        """Создаёт транзакцию, начисляет баланс и отправляет уведомления.

        FOR UPDATE lock already acquired by caller — do NOT acquire again here.
        """
        if payment.transaction_id:
            logger.info('RioPay платеж уже привязан к транзакции', order_id=payment.order_id, trigger=trigger)
            return True

        # --- Guest purchase flow (landing page / gift) ---
        riopay_metadata = dict(getattr(payment, 'metadata_json', {}) or {})
        from app.services.payment.common import try_fulfill_guest_purchase

        guest_result = await try_fulfill_guest_purchase(
            db,
            metadata=riopay_metadata,
            payment_amount_kopeks=payment.amount_kopeks,
            provider_payment_id=str(riopay_order_id) if riopay_order_id else payment.order_id,
            provider_name='riopay',
        )
        if guest_result is not None:
            return True

        # Получаем пользователя
        user = await get_user_by_id(db, payment.user_id)
        if not user:
            logger.error(
                'Пользователь не найден для RioPay платежа',
                user_id=payment.user_id,
                order_id=payment.order_id,
                trigger=trigger,
            )
            return False

        # Создаем транзакцию (commit=False to keep FOR UPDATE lock intact)
        transaction = await create_transaction(
            db,
            user_id=payment.user_id,
            type=TransactionType.DEPOSIT,
            amount_kopeks=payment.amount_kopeks,
            description=f'Пополнение через RioPay (#{riopay_order_id or payment.order_id})',
            payment_method=PaymentMethod.RIOPAY,
            external_id=str(riopay_order_id) if riopay_order_id else payment.order_id,
            is_completed=True,
            created_at=getattr(payment, 'created_at', None),
            commit=False,
        )

        # Связываем платеж с транзакцией (inline — no commit to preserve lock)
        payment.transaction_id = transaction.id
        payment.updated_at = datetime.now(UTC)
        await db.flush()

        old_balance = user.balance_kopeks
        was_first_topup = not user.has_made_first_topup

        # Атомарное начисление баланса через SQL UPDATE, чтобы избежать race condition
        # при одновременных вебхуках / check_riopay_payment_status
        update_values: dict[str, Any] = {
            UserModel.balance_kopeks: UserModel.balance_kopeks + payment.amount_kopeks,
            UserModel.updated_at: datetime.now(UTC),
        }
        if was_first_topup and not user.referred_by_id:
            update_values[UserModel.has_made_first_topup] = True

        await db.execute(update(UserModel).where(UserModel.id == user.id).values(update_values))

        promo_group = user.get_primary_promo_group()
        subscription = getattr(user, 'subscription', None)
        referrer_info = format_referrer_info(user)
        topup_status = 'Первое пополнение' if was_first_topup else 'Пополнение'

        await db.commit()

        # Emit deferred side-effects after atomic commit (events, promo group checks)
        try:
            from app.database.crud.transaction import emit_transaction_side_effects

            await emit_transaction_side_effects(
                db,
                transaction,
                amount_kopeks=payment.amount_kopeks,
                user_id=payment.user_id,
                type=TransactionType.DEPOSIT,
                payment_method=PaymentMethod.RIOPAY,
                external_id=str(riopay_order_id) if riopay_order_id else payment.order_id,
            )
        except Exception as error:
            logger.error('Ошибка emit_transaction_side_effects RioPay', error=error)

        # Обработка реферального пополнения
        try:
            from app.services.referral_service import process_referral_topup

            await process_referral_topup(
                db, user.id, payment.amount_kopeks, getattr(self, 'bot', None), source_transaction_id=transaction.id
            )
        except Exception as error:
            logger.error('Ошибка обработки реферального пополнения RioPay', error=error)

        await db.refresh(user)
        await db.refresh(payment)

        # Отправка уведомления админам
        if getattr(self, 'bot', None):
            try:
                from app.services.admin_notification_service import (
                    AdminNotificationService,
                )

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
                logger.error('Ошибка отправки админ уведомления RioPay', error=error)

        # Отправка уведомления пользователю (только Telegram-пользователям)
        if getattr(self, 'bot', None) and user.telegram_id and settings.is_notifications_enabled():
            try:
                display_name = settings.get_riopay_display_name()

                keyboard = await self.build_topup_success_keyboard(user)
                message = (
                    get_texts(getattr(user, 'language', None) or settings.DEFAULT_LANGUAGE)
                    .t(
                        'PAYMENT_NOTICE_000',
                        '✅ <b>Пополнение успешно!</b>\n\n💰 Сумма: {v0}\n💳 Способ: {v1}\n🆔 Транзакция: {v2}\n\nБаланс пополнен автоматически!',
                    )
                    .format(v0=settings.format_price(payment.amount_kopeks), v1=display_name, v2=transaction.id)
                )

                await self.bot.send_message(
                    user.telegram_id,
                    message,
                    parse_mode='HTML',
                    reply_markup=keyboard,
                )
            except Exception as error:
                logger.error('Ошибка отправки уведомления пользователю RioPay', error=error)

        # Автопокупка подписки и уведомление о корзине
        try:
            from app.services.payment.common import send_cart_notification_after_topup

            await send_cart_notification_after_topup(user, payment.amount_kopeks, db, getattr(self, 'bot', None))
        except Exception as error:
            logger.error(
                'Ошибка при работе с сохраненной корзиной для пользователя', user_id=user.id, error=error, exc_info=True
            )

        logger.info(
            'Обработан RioPay платеж',
            order_id=payment.order_id,
            user_id=payment.user_id,
            trigger=trigger,
        )

        return True

    async def check_riopay_payment_status(
        self,
        db: AsyncSession,
        order_id: str,
    ) -> dict[str, Any] | None:
        """
        Проверяет статус платежа через API.
        """
        try:
            payment = await get_riopay_payment_by_order_id(db, order_id)
            if not payment:
                logger.warning('RioPay payment not found', order_id=order_id)
                return None

            if payment.is_paid:
                return {
                    'payment': payment,
                    'status': 'success',
                    'is_paid': True,
                }

            # Проверяем через API по riopay_order_id (UUID)
            if payment.riopay_order_id:
                try:
                    order_data = await riopay_service.get_order(payment.riopay_order_id)
                    riopay_status = order_data.get('status')

                    if riopay_status:
                        status_info = RIOPAY_STATUS_MAP.get(riopay_status, ('pending', False))
                        internal_status, is_paid = status_info

                        if is_paid:
                            # Проверка суммы ДО обновления статуса
                            api_amount = order_data.get('amount')
                            if api_amount is not None:
                                expected = payment.amount_kopeks / 100
                                if abs(float(api_amount) - expected) > 0.01:
                                    logger.error(
                                        'RioPay amount mismatch (API check)',
                                        expected=expected,
                                        received=api_amount,
                                        order_id=payment.order_id,
                                    )
                                    await update_riopay_payment_status(
                                        db=db,
                                        payment=payment,
                                        status='amount_mismatch',
                                        is_paid=False,
                                        riopay_order_id=payment.riopay_order_id,
                                        callback_payload={
                                            'check_source': 'api',
                                            'riopay_order_data': order_data,
                                        },
                                    )
                                    return {
                                        'payment': payment,
                                        'status': 'amount_mismatch',
                                        'is_paid': False,
                                    }

                            # Lock payment row before finalization (TOCTOU race protection)
                            locked = await get_riopay_payment_by_id_for_update(db, payment.id)
                            if not locked:
                                logger.error(
                                    'RioPay status check: не удалось заблокировать платёж',
                                    payment_id=payment.id,
                                )
                            elif locked.is_paid:
                                # Another concurrent handler already processed — skip
                                logger.info(
                                    'RioPay платеж уже оплачен после блокировки',
                                    order_id=locked.order_id,
                                )
                                payment = locked
                            else:
                                payment = locked
                                logger.info('RioPay payment confirmed via API', order_id=payment.order_id)

                                callback_payload = {
                                    'check_source': 'api',
                                    'riopay_order_data': order_data,
                                }

                                # Inline field updates — NO intermediate commit
                                payment.status = 'success'
                                payment.is_paid = True
                                payment.paid_at = datetime.now(UTC)
                                payment.updated_at = datetime.now(UTC)
                                if order_data.get('paymentType') is not None:
                                    payment.payment_method = order_data.get('paymentType')
                                payment.callback_payload = callback_payload
                                await db.flush()

                                await self._finalize_riopay_payment(
                                    db,
                                    payment,
                                    riopay_order_id=payment.riopay_order_id,
                                    trigger='api_check',
                                )
                        elif internal_status != payment.status:
                            # Обновляем статус если изменился
                            payment = await update_riopay_payment_status(
                                db=db,
                                payment=payment,
                                status=internal_status,
                            )

                except Exception as e:
                    logger.error('Error checking RioPay payment status via API', e=e)

            return {
                'payment': payment,
                'status': payment.status or 'pending',
                'is_paid': payment.is_paid,
            }

        except Exception as e:
            logger.exception('RioPay: ошибка проверки статуса', e=e)
            return None
