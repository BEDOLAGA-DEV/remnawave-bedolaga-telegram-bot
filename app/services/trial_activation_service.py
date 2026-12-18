from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime

import structlog
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.database.crud.subscription import decrement_subscription_server_counts
from app.database.crud.transaction import create_transaction
from app.database.crud.user import add_user_balance, lock_user_for_pricing, subtract_user_balance
from app.database.models import PaymentMethod, Subscription, TransactionType, User


logger = structlog.get_logger(__name__)


class TrialPaymentError(Exception):
    """Base exception for trial activation payment issues."""


@dataclass(slots=True)
class TrialPaymentInsufficientFunds(TrialPaymentError):
    required_amount: int
    balance_amount: int

    @property
    def missing_amount(self) -> int:
        return max(0, self.required_amount - self.balance_amount)


class TrialPaymentChargeFailed(TrialPaymentError):
    """Raised when balance charge could not be completed."""


@dataclass(slots=True)
class TrialActivationReversionResult:
    refunded: bool = True
    subscription_rolled_back: bool = True


async def claim_trial_for_user(db: AsyncSession, user_id: int) -> User | None:
    """Locks the user row and marks the trial as taken, or returns ``None``.

    Two activations of the same person (double tap, bot + cabinet at once) must
    not both pass the trial gate. The row lock (``lock_user_for_pricing``)
    serialises them, and the gate is checked again on the freshly loaded row:
    the second request sees the first one's ``trial_used_at`` and gets ``None``.

    Nothing is committed here. The mark is flushed so that the caller's next
    commit (the balance charge or ``create_trial_subscription``) stores it
    together with the activation; until then the lock stays held. On refusal
    the lock is kept until the request's session ends: rolling back here would
    expire objects the caller still reads.
    """
    # populate_existing inside the lock would overwrite unsaved changes.
    await db.flush()
    user = await lock_user_for_pricing(db, user_id)
    if user.is_trial_already_used():
        return None
    user.trial_used_at = datetime.now(UTC)
    await db.flush()
    return user


async def release_trial_claim(db: AsyncSession, user_id: int) -> None:
    """Gives the trial back when activation failed before a subscription existed.

    The caller only uses it for a user who passed the trial gate, so an older
    mark (one an admin reset already overrode) is equivalent to none. Errors
    are logged, not raised: this runs inside failure handling.
    """
    try:
        await db.execute(update(User).where(User.id == user_id).values(trial_used_at=None))
    except Exception as error:  # pragma: no cover - defensive logging
        logger.warning('Failed to release trial claim after failed activation', user_id=user_id, error=error)


def get_trial_activation_charge_amount() -> int:
    """Returns the configured activation charge in kopeks if payment is enabled."""

    if not settings.is_trial_paid_activation_enabled():
        return 0

    try:
        price_kopeks = int(settings.get_trial_activation_price() or 0)
    except (TypeError, ValueError):  # pragma: no cover - defensive
        price_kopeks = 0

    return max(0, price_kopeks)


def preview_trial_activation_charge(user: User) -> int:
    """Validates that the user can afford the trial activation charge."""

    price_kopeks = get_trial_activation_charge_amount()
    if price_kopeks <= 0:
        return 0

    balance = int(getattr(user, 'balance_kopeks', 0) or 0)
    if balance < price_kopeks:
        raise TrialPaymentInsufficientFunds(price_kopeks, balance)

    return price_kopeks


async def charge_trial_activation_if_required(
    db: AsyncSession,
    user: User,
    *,
    description: str | None = None,
) -> int:
    """Charges the user's balance if paid trial activation is enabled.

    Returns the charged amount in kopeks. If payment is not required or the
    configured price is zero, the function returns ``0``.
    """

    price_kopeks = preview_trial_activation_charge(user)
    if price_kopeks <= 0:
        return 0

    charge_description = description or 'Активация триальной подписки'

    success = await subtract_user_balance(
        db,
        user,
        price_kopeks,
        charge_description,
        mark_as_paid_subscription=True,
    )
    if not success:
        raise TrialPaymentChargeFailed

    # Создаём транзакцию для учёта списания за триал
    await create_transaction(
        db,
        user_id=user.id,
        type=TransactionType.SUBSCRIPTION_PAYMENT,
        amount_kopeks=price_kopeks,
        description=charge_description,
        payment_method=PaymentMethod.BALANCE,
    )

    return int(price_kopeks)


async def refund_trial_activation_charge(
    db: AsyncSession,
    user: User,
    amount_kopeks: int,
    *,
    description: str | None = None,
) -> bool:
    """Refunds a previously charged trial activation amount back to the user."""

    if amount_kopeks <= 0:
        return True

    refund_description = description or 'Возврат оплаты за активацию триальной подписки'

    success = await add_user_balance(
        db,
        user,
        amount_kopeks,
        refund_description,
        transaction_type=TransactionType.REFUND,
    )

    if not success:
        logger.error(
            'Failed to refund kopeks for user during trial activation rollback',
            amount_kopeks=amount_kopeks,
            getattr=getattr(user, 'id', '<unknown>'),
        )

    return success


async def rollback_trial_subscription_activation(
    db: AsyncSession,
    subscription: Subscription | None,
) -> bool:
    """Attempts to undo a previously created trial subscription.

    Returns ``True`` when the rollback succeeds or when ``subscription`` is
    falsy. In case of a database failure the function returns ``False`` after
    logging the error so callers can decide how to proceed.
    """

    if not subscription:
        return True

    try:
        await decrement_subscription_server_counts(db, subscription)
    except Exception as error:  # pragma: no cover - defensive logging
        logger.error(
            'Failed to decrement server counters during trial rollback', user_id=subscription.user_id, error=error
        )

    try:
        # The trial never reached the user: give the right to a trial back.
        owner = await db.get(User, subscription.user_id)
        if owner is not None:
            owner.trial_used_at = None
        await db.delete(subscription)
        await db.commit()
    except Exception as error:  # pragma: no cover - defensive logging
        logger.error(
            'Failed to remove trial subscription after charge failure',
            getattr=getattr(subscription, 'id', '<unknown>'),
            error=error,
        )
        await db.rollback()
        return False

    return True


async def revert_trial_activation(
    db: AsyncSession,
    user: User,
    subscription: Subscription | None,
    charged_amount: int,
    *,
    refund_description: str | None = None,
) -> TrialActivationReversionResult:
    """Rolls back a trial subscription and refunds any charged amount."""

    rollback_success = await rollback_trial_subscription_activation(db, subscription)
    refund_success = await refund_trial_activation_charge(
        db,
        user,
        charged_amount,
        description=refund_description,
    )

    try:
        await db.refresh(user)
    except Exception as error:  # pragma: no cover - defensive logging
        logger.warning(
            'Failed to refresh user after reverting trial activation',
            getattr=getattr(user, 'id', '<unknown>'),
            error=error,
        )

    return TrialActivationReversionResult(
        refunded=refund_success,
        subscription_rolled_back=rollback_success,
    )
