"""Create Payred invoices and idempotently apply verified payments."""

import re
from collections.abc import Callable
from datetime import UTC, datetime
from uuid import uuid4

import structlog
from sqlalchemy import exists, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.database.crud.transaction import create_transaction, emit_transaction_side_effects
from app.database.models import GuestPurchase, PaymentMethod, PayredPayment, Transaction, TransactionType, User
from app.services import payred_service
from app.services.payment_method_config_service import get_enabled_methods_for_user
from app.services.payred_service import PayredAPIError, PayredValidationError


logger = structlog.get_logger(__name__)
_EVENTS = {
    'invoice.created': 1,
    'invoice.expired': 2,
    'invoice.cancelled': 3,
    'invoice.paid': 3,
}


def _positive_identifier(value: object) -> bool:
    return type(value) is int and 0 < value < 2**63


def _amount_kopeks(value: object) -> int | None:
    if not isinstance(value, str) or not re.fullmatch(r'[0-9]{1,10}(?:\.[0-9]{1,2})?', value):
        return None
    integer, _, fraction = value.partition('.')
    return int(integer) * 100 + int(fraction.ljust(2, '0'))


def _verify_invoice(payment: PayredPayment, remote: dict) -> dict:
    invoice = remote.get('invoice')
    if (
        remote.get('mode') != 'live'
        or not isinstance(invoice, dict)
        or invoice.get('environment') != 'live'
        or not _positive_identifier(invoice.get('id'))
        or not _positive_identifier(invoice.get('projectId'))
        or invoice.get('orderId') != payment.order_id
        or invoice.get('currency') != 'RUB'
        or _amount_kopeks(invoice.get('amount')) != payment.amount_kopeks
        or not isinstance(invoice.get('status'), str)
        or invoice['status'] not in payred_service.STATUSES
        or (payment.payred_invoice_id is not None and invoice['id'] != payment.payred_invoice_id)
        or (payment.payred_project_id is not None and invoice['projectId'] != payment.payred_project_id)
    ):
        raise PayredValidationError('Invoice data does not match the local order')
    return invoice


def _invoice_time(value: object) -> datetime:
    if not isinstance(value, str):
        raise PayredValidationError('Invalid invoice timestamp')
    try:
        result = datetime.fromisoformat(value)
    except ValueError as error:
        raise PayredValidationError('Invalid invoice timestamp') from error
    if result.tzinfo is None:
        raise PayredValidationError('Invoice timestamp must include a timezone')
    return result.astimezone(UTC)


async def _get_locked_payment(db: AsyncSession, payment_id: int) -> PayredPayment | None:
    return await db.scalar(
        select(PayredPayment)
        .where(PayredPayment.id == payment_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )


async def get_payred_checkout_policy(db: AsyncSession, user: User) -> dict | None:
    if not settings.is_payred_enabled() or user.restriction_topup:
        return None
    completed_deposit = await db.scalar(
        select(
            exists().where(
                Transaction.user_id == user.id,
                Transaction.type == TransactionType.DEPOSIT.value,
                Transaction.is_completed.is_(True),
            )
        )
    )
    methods = await get_enabled_methods_for_user(db, user, is_first_topup=not completed_deposit)
    return next((method for method in methods if method['id'] == 'payred'), None)


class PayredPaymentMixin:
    async def create_payred_payment(
        self,
        db: AsyncSession,
        *,
        user_id: int | None,
        amount_kopeks: int,
        description: str = 'Пополнение баланса',
        return_url: str | None = None,
        cancel_url: str | None = None,
        metadata: dict | None = None,
    ) -> dict | None:
        if not settings.is_payred_enabled() or type(amount_kopeks) is not int or not 0 < amount_kopeks <= 2**31 - 1:
            return None
        user = await db.get(User, user_id) if user_id is not None else None
        if user_id is None:
            if not (metadata or {}).get('purchase_token'):
                return None
        elif user is None or user.status == 'deleted' or user.restriction_topup:
            return None

        low, high = settings.PAYRED_MIN_AMOUNT_KOPEKS, settings.PAYRED_MAX_AMOUNT_KOPEKS
        if user is not None:
            config = await get_payred_checkout_policy(db, user)
            if config is None:
                return None
            low, high = config['min_amount_kopeks'], config['max_amount_kopeks']
        if not low <= amount_kopeks <= high:
            return None

        order_id = f'bedolaga-{uuid4().hex}'
        payment = PayredPayment(
            user_id=user_id,
            order_id=order_id,
            amount_kopeks=amount_kopeks,
            description=description,
            metadata_json=metadata,
        )
        db.add(payment)
        await db.flush()
        local_id = payment.id
        # Save the order and any guest purchase before exposing a provider invoice.
        await db.commit()
        try:
            remote = await payred_service.create_invoice(order_id, amount_kopeks, description, return_url, cancel_url)
            checkout_url = remote.get('checkoutUrl')
            if not isinstance(checkout_url, str) or not payred_service.valid_https_url(
                checkout_url, host='go.payred.io'
            ):
                raise PayredValidationError('Invalid Payred checkout URL')
            payment = await _get_locked_payment(db, local_id)
            if payment is None:
                raise PayredValidationError('Local invoice no longer exists')
            invoice = _verify_invoice(payment, remote)
            payment.payred_invoice_id = invoice['id']
            payment.payred_project_id = invoice['projectId']
            payment.payment_url = checkout_url
            payment.expires_at = _invoice_time(invoice.get('expiresAt'))
            result = {
                'local_payment_id': local_id,
                'payment_id': invoice['id'],
                'order_id': order_id,
                'payment_url': checkout_url,
                'expires_at': payment.expires_at.isoformat(),
            }
            await db.commit()
            return result
        except (PayredAPIError, PayredValidationError):
            await db.rollback()
            logger.warning('Payred invoice creation unresolved', local_payment_id=local_id)
            return None

    async def process_payred_callback(
        self, db: AsyncSession, payload: dict, *, schedule_followup: Callable[[int, int | None], None] | None = None
    ) -> bool:
        event_type = payload.get('type')
        order_id = payload.get('orderId')
        invoice_id = payload.get('invoiceId')
        project_id = payload.get('projectId')
        if (
            not isinstance(event_type, str)
            or event_type not in _EVENTS
            or type(payload.get('revision')) is not int
            or payload['revision'] != _EVENTS[event_type]
            or not _positive_identifier(invoice_id)
            or not _positive_identifier(project_id)
            or payload.get('environment') != 'live'
            or not isinstance(order_id, str)
        ):
            raise PayredValidationError('Invalid invoice event')
        try:
            payment = await db.scalar(select(PayredPayment).where(PayredPayment.order_id == order_id))
            if payment is None:
                # A landing purchase may still be committing on receipt of the first event.
                if order_id.startswith('bedolaga-'):
                    raise PayredAPIError('Local invoice is not yet available')
                return True
            if (
                payload.get('currency') != 'RUB'
                or _amount_kopeks(payload.get('amount')) != payment.amount_kopeks
                or (payment.payred_invoice_id is not None and payment.payred_invoice_id != invoice_id)
                or (payment.payred_project_id is not None and payment.payred_project_id != project_id)
            ):
                raise PayredValidationError('Event does not match the local order')
            if payment.is_paid or event_type == 'invoice.created':
                return True
            remote = await payred_service.get_invoice(invoice_id)
            invoice = _verify_invoice(payment, remote)
            if invoice['id'] != invoice_id or invoice['projectId'] != project_id:
                raise PayredValidationError('Event does not match the Payred invoice')
            if event_type == 'invoice.paid' and invoice['status'] != 'paid':
                raise PayredAPIError('Payred paid event is not yet confirmed')
            await self._accept_payred_state(db, payment, remote, schedule_followup=schedule_followup)
            return True
        except BaseException:
            await db.rollback()
            raise

    async def check_payred_payment_status(self, db: AsyncSession, local_payment_id: int) -> dict | None:
        payment = await db.get(PayredPayment, local_payment_id)
        if payment is None:
            return None
        if not payment.is_paid and payment.payred_invoice_id is not None:
            try:
                remote = await payred_service.get_invoice(payment.payred_invoice_id)
                payment = await self._accept_payred_state(db, payment, remote)
            except (PayredAPIError, PayredValidationError):
                await db.rollback()
                logger.warning('Payred invoice status unresolved', local_payment_id=local_payment_id)
                payment = await db.get(PayredPayment, local_payment_id)
        return {'payment': payment, 'status': payment.status, 'is_paid': payment.is_paid} if payment else None

    async def _accept_payred_state(
        self,
        db: AsyncSession,
        payment: PayredPayment,
        remote: dict,
        *,
        schedule_followup: Callable[[int, int | None], None] | None = None,
    ) -> PayredPayment:
        try:
            payment_id, owner_id = payment.id, payment.user_id
            # Account merge locks the user before reassigning payment rows.
            user = (
                await db.scalar(
                    select(User).where(User.id == owner_id).with_for_update().execution_options(populate_existing=True)
                )
                if owner_id is not None
                else None
            )
            payment = await _get_locked_payment(db, payment_id)
            if payment is None or payment.user_id != owner_id:
                raise PayredAPIError('Local order changed during verification')
            invoice = _verify_invoice(payment, remote)
            payment.payred_invoice_id = invoice['id']
            payment.payred_project_id = invoice['projectId']
            payment.expires_at = _invoice_time(invoice.get('expiresAt'))
            new_credit = False
            purchase_id = None
            if not payment.is_paid and invoice['status'] == 'paid':
                paid_at = _invoice_time(invoice.get('paidAt'))
                token = (payment.metadata_json or {}).get('purchase_token')
                if token:
                    purchase = await db.scalar(
                        select(GuestPurchase)
                        .where(GuestPurchase.token == token)
                        .with_for_update()
                        .execution_options(populate_existing=True)
                    )
                    if (
                        purchase is None
                        or purchase.currency != 'RUB'
                        or purchase.amount_kopeks != payment.amount_kopeks
                        or purchase.payment_method != 'payred'
                        or (purchase.payment_id and purchase.payment_id != payment.order_id)
                    ):
                        raise PayredValidationError('Guest purchase does not match the local order')
                    if purchase.status in ('pending', 'expired'):
                        purchase.status = 'paid'
                        purchase.payment_id = payment.order_id
                        purchase.paid_at = paid_at
                        purchase_id = purchase.id
                else:
                    if user is None or user.status == 'deleted':
                        raise PayredValidationError('Payment owner is no longer available')
                    tx = await create_transaction(
                        db,
                        user_id=user.id,
                        type=TransactionType.DEPOSIT,
                        amount_kopeks=payment.amount_kopeks,
                        description=payment.description or 'Пополнение через Payred',
                        payment_method=PaymentMethod.PAYRED,
                        external_id=payment.order_id,
                        commit=False,
                    )
                    user.balance_kopeks += payment.amount_kopeks
                    user.updated_at = datetime.now(UTC)
                    payment.transaction_id = tx.id
                    new_credit = True
                payment.status = 'paid'
                payment.is_paid = True
                payment.paid_at = paid_at
            elif not payment.is_paid and payment.status == 'pending':
                payment.status = invoice['status']
            await db.commit()
        except BaseException:
            await db.rollback()
            raise
        if purchase_id is not None or new_credit:
            if schedule_followup:
                schedule_followup(payment_id, purchase_id)
            else:
                await self._after_payred_payment(db, payment_id, purchase_id)
                payment = await db.get(PayredPayment, payment_id, populate_existing=True)
        return payment

    async def _after_payred_payment(self, db: AsyncSession, payment_id: int, purchase_id: int | None) -> None:
        if purchase_id is not None:
            from app.services.guest_purchase_service import (
                _create_nalogo_receipt_for_purchase,
                fulfill_purchase,
                notify_gift_claim_available,
            )

            try:
                purchase = await db.get(GuestPurchase, purchase_id)
                if purchase.is_gift:
                    if purchase.buyer:
                        try:
                            await _create_nalogo_receipt_for_purchase(db, purchase, purchase.buyer)
                        except Exception:
                            await db.rollback()
                            purchase = await db.get(GuestPurchase, purchase_id)
                    await notify_gift_claim_available(
                        purchase,
                        tariff_name=purchase.tariff.name if purchase.tariff else '',
                        period_days=purchase.period_days,
                    )
                else:
                    await fulfill_purchase(db, purchase.token)
            except Exception:
                await db.rollback()
                logger.warning('Payred guest fulfillment follow-up failed', local_payment_id=payment_id)
            return
        from app.services.payment.common import send_cart_notification_after_topup
        from app.services.referral_service import process_referral_topup

        payment = await db.get(PayredPayment, payment_id)
        owner_id, amount, order_id, transaction_id = (
            payment.user_id,
            payment.amount_kopeks,
            payment.order_id,
            payment.transaction_id,
        )

        async def emit() -> None:
            transaction = await db.get(Transaction, transaction_id)
            await emit_transaction_side_effects(
                db,
                transaction,
                amount_kopeks=amount,
                user_id=owner_id,
                type=TransactionType.DEPOSIT,
                payment_method=PaymentMethod.PAYRED,
                external_id=order_id,
            )

        async def referral() -> None:
            await process_referral_topup(db, owner_id, amount, getattr(self, 'bot', None))
            user = await db.get(User, owner_id)
            if not user.has_made_first_topup and not user.referred_by_id:
                user.has_made_first_topup = True
                await db.commit()

        async def notify() -> None:
            user = await db.get(User, owner_id)
            await self._send_payment_success_notification(
                user.telegram_id, amount, user, db=db, payment_method_title='Payred'
            )

        async def cart() -> None:
            user = await db.get(User, owner_id)
            await send_cart_notification_after_topup(user, amount, db, getattr(self, 'bot', None))

        for effect in (emit, referral, notify, cart):
            try:
                await effect()
            except Exception:
                await db.rollback()
                logger.warning('Payred payment follow-up failed', local_payment_id=payment_id, effect=effect.__name__)
