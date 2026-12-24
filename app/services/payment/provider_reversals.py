"""Возврат или чарджбэк по уже оплаченному платежу провайдера — общий для всех шлюзов.

Шлюз сообщает о возврате (полном, частичном) или проигранном чарджбэке. Деньги,
комиссия пригласившего и билеты розыгрышей меняются только по аутентифицированному
уведомлению (подпись шлюза, покрывающая статус и сумму, или подтверждение через API
шлюза) — это проверяет вызывающий до ``apply_reversal``.

* Деньги шли на баланс (DEPOSIT) — списание как у YooKassa: не ниже нуля, транзакцией
  REFUND (``apply_provider_refund``), с той же долей комиссии и билетов.
* Платёж сразу выдал подписку (SUBSCRIPTION_PAYMENT) — баланс не трогается,
  сторнируются только доля комиссии и билеты.
* ``debit_balance=False`` (Platega: проигранный чарджбэк) — баланс оставлен админу,
  комиссия и билеты сторнируются.
* Гостевая покупка без транзакции — билеты розыгрышей за неё аннулируются (после commit).
* Возврат до зачисления — платёж помечается, и поздний «оплачен» его не зачислит
  (``reversal_blocks_credit``).

Идемпотентность — по ключу операции шлюза (id возврата или накопленная сумма) в
``metadata_json.provider_reversals`` строки платежа, взятой ``FOR UPDATE``. Порядок
блокировок вызывающего: строка платежа-источника (``lock_source_for_refund``) →
плательщик → строка платежа шлюза. Тревога админам — после commit
(``after_reversal_commit``), тексты — ключи локали ``PAYMENT_REVERSAL_ALERT_*``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import structlog
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database.models import PaymentMethod, Transaction, TransactionType


logger = structlog.get_logger(__name__)
# Отдельный логгер: error уходит в журнал ошибок и админ-чат (как у возвратов YooKassa).
alert_logger = structlog.get_logger('app.payment_refund_alert')

STATE_KEY = 'provider_reversals'

KIND_DEBITED = 'debited'
KIND_SHORTFALL = 'shortfall'
KIND_DIRECT_PURCHASE = 'direct_purchase'
KIND_BALANCE_KEPT = 'balance_kept'
KIND_GUEST = 'guest'
KIND_BEFORE_PAID = 'before_paid'
KIND_REVIEW = 'review'
KIND_UNVERIFIED = 'unverified'

_ALERT_KEYS = {
    KIND_DEBITED: 'PAYMENT_REVERSAL_ALERT_DEBITED',
    KIND_SHORTFALL: 'PAYMENT_REVERSAL_ALERT_SHORTFALL',
    KIND_DIRECT_PURCHASE: 'PAYMENT_REVERSAL_ALERT_DIRECT_PURCHASE',
    KIND_BALANCE_KEPT: 'PAYMENT_REVERSAL_ALERT_BALANCE_KEPT',
    KIND_GUEST: 'PAYMENT_REVERSAL_ALERT_GUEST',
    KIND_BEFORE_PAID: 'PAYMENT_REVERSAL_ALERT_BEFORE_PAID',
    KIND_REVIEW: 'PAYMENT_REVERSAL_ALERT_REVIEW',
    KIND_UNVERIFIED: 'PAYMENT_REVERSAL_ALERT_UNVERIFIED',
}


@dataclass(frozen=True)
class Reversal:
    """Одна операция возврата/чарджбэка шлюза.

    ``key`` — идентификатор операции для идемпотентности. Сумма — одно из трёх:
    ``amount_kopeks`` (сумма этой операции), ``cumulative_kopeks`` (возвращено всего по
    данным шлюза) или ничего — весь остаток платежа.
    """

    provider: str
    payment_method: PaymentMethod
    status: str
    key: str
    amount_kopeks: int | None = None
    cumulative_kopeks: int | None = None
    debit_balance: bool = True


@dataclass
class ReversalOutcome:
    kind: str
    provider: str
    status: str
    payment_id: int | None
    user_id: int | None
    reversed_kopeks: int = 0
    provider_result: Any | None = None
    payment_method: PaymentMethod | None = None
    guest_purchase_id: int | None = None
    guest_token: str | None = None
    context: dict[str, Any] = field(default_factory=dict)


def _state(payment: Any) -> dict[str, Any]:
    return dict((getattr(payment, 'metadata_json', None) or {}).get(STATE_KEY) or {})


def _store_state(payment: Any, state: dict[str, Any]) -> None:
    payment.metadata_json = {**(getattr(payment, 'metadata_json', None) or {}), STATE_KEY: state}


def reversal_blocks_credit(payment: Any) -> bool:
    """Возврат/чарджбэк уже учтён: поздний «оплачен» не зачисляет второй раз."""
    state = _state(payment)
    return bool(state.get('before_paid') or state.get('total'))


def _guest_purchase_token(payment: Any) -> str | None:
    from app.services.payment.common import _extract_guest_purchase_token

    return _extract_guest_purchase_token(getattr(payment, 'metadata_json', None))


async def lock_payment_source(db: AsyncSession, model: Any, payment_id: int) -> int | None:
    """Первая блокировка пути возврата: транзакция платежа, прочитанная из базы заново."""
    from app.services.payment_refund_share import lock_source_for_refund

    transaction_id = await db.scalar(
        select(model.transaction_id).where(model.id == payment_id).execution_options(populate_existing=True)
    )
    await lock_source_for_refund(db, transaction_id)
    return transaction_id


async def apply_reversal(
    db: AsyncSession, payment: Any, reversal: Reversal, *, payment_amount_kopeks: int
) -> ReversalOutcome | None:
    """Учитывает операцию возврата/чарджбэка. Без commit; ``None`` — уже учтена или нечего."""
    state = _state(payment)
    keys = dict(state.get('keys') or {})
    if reversal.key in keys:
        return None
    done = int(state.get('total') or 0)
    payment_amount = max(int(payment_amount_kopeks), 0)
    if reversal.cumulative_kopeks is not None:
        delta = min(int(reversal.cumulative_kopeks), payment_amount) - done
    elif reversal.amount_kopeks is None:
        delta = payment_amount - done
    else:
        delta = min(int(reversal.amount_kopeks), payment_amount - done)
    delta = max(delta, 0)
    keys[reversal.key] = delta
    state.update(keys=keys, total=done + delta, last_status=reversal.status)

    outcome = ReversalOutcome(
        kind=KIND_REVIEW,
        provider=reversal.provider,
        status=reversal.status,
        payment_id=getattr(payment, 'id', None),
        user_id=getattr(payment, 'user_id', None),
        reversed_kopeks=delta,
    )
    transaction_id = getattr(payment, 'transaction_id', None)
    if delta <= 0:
        _store_state(payment, state)
        return None

    if transaction_id is not None:
        source = await db.scalar(
            select(Transaction).where(Transaction.id == transaction_id).execution_options(populate_existing=True)
        )
        if source is not None and source.type == TransactionType.DEPOSIT.value and reversal.debit_balance:
            from app.services.payment.provider_refunds import apply_provider_refund

            result = await apply_provider_refund(
                db,
                user_id=source.user_id,
                payment_method=reversal.payment_method,
                refund_external_id=f'{reversal.provider}_refund:{reversal.key}'[:255],
                refund_kopeks=delta,
                description=f'Возврат платежа {reversal.provider} #{getattr(payment, "id", "")}',
                source_transaction_id=source.id,
            )
            outcome.provider_result = result
            outcome.payment_method = reversal.payment_method
            outcome.kind = KIND_SHORTFALL if result.shortfall_kopeks else KIND_DEBITED
        elif source is not None:
            from app.services.payment_refund_share import reverse_rewards_for_refund

            await reverse_rewards_for_refund(db, source.id, delta)
            outcome.kind = KIND_DIRECT_PURCHASE if source.type != TransactionType.DEPOSIT.value else KIND_BALANCE_KEPT
    elif _guest_purchase_token(payment) is not None:
        outcome.guest_token = _guest_purchase_token(payment)
        outcome.kind = KIND_GUEST
    elif not getattr(payment, 'is_paid', False):
        state['before_paid'] = True
        outcome.kind = KIND_BEFORE_PAID
    _store_state(payment, state)
    return outcome


def mark_review(
    payment: Any, *, provider: str, status: str, money_returned: bool = True, **context: Any
) -> ReversalOutcome | None:
    """Статус сохранён, деньги и награды не тронуты (сумма не подтверждена, спор открыт).

    ``money_returned`` — деньги точно вернулись плательщику (возврат, просто сумма
    неизвестна); у гостевой покупки без транзакции тогда аннулируются её билеты. Для
    открытого спора — ``False``. Тревожит один раз на статус. Без commit.
    """
    state = _state(payment)
    seen = list(state.get('reviewed') or [])
    if status in seen:
        return None
    seen.append(status)
    state['reviewed'] = seen
    if not getattr(payment, 'is_paid', False) and getattr(payment, 'transaction_id', None) is None:
        # Спор или возврат до зачисления: поздний «оплачен» деньги уже не зачислит.
        state['before_paid'] = True
    _store_state(payment, state)
    guest_token = None
    if money_returned and getattr(payment, 'transaction_id', None) is None:
        guest_token = _guest_purchase_token(payment)
    return ReversalOutcome(
        kind=KIND_GUEST if guest_token else KIND_REVIEW,
        provider=provider,
        status=status,
        payment_id=getattr(payment, 'id', None),
        user_id=getattr(payment, 'user_id', None),
        guest_token=guest_token,
        context=context,
    )


def alert_review(provider: str, *, status: str, **context: Any) -> None:
    """Статус сохранён, деньги и награды не тронуты — для строк без ``metadata_json``."""
    _alert(KIND_REVIEW, provider=provider, status=status, **context)


def alert_unverified(provider: str, *, status: str, **context: Any) -> None:
    """Уведомление не подтверждено API шлюза: ничего не менялось, шлюз повторит."""
    _alert(KIND_UNVERIFIED, provider=provider, status=status, **context)


def _alert(kind: str, **context: Any) -> None:
    from app.config import settings
    from app.localization.texts import get_texts

    alert_logger.error(get_texts(settings.DEFAULT_LANGUAGE).t(_ALERT_KEYS[kind]), alert_kind=kind, **context)


async def after_reversal_commit(db: AsyncSession, outcome: ReversalOutcome | None) -> None:
    """После commit: события транзакции возврата, уведомления о сторно, билеты гостя, тревога."""
    if outcome is None:
        return
    context = {
        'provider': outcome.provider,
        'status': outcome.status,
        'payment_id': outcome.payment_id,
        'user_id': outcome.user_id,
        'reversed_kopeks': outcome.reversed_kopeks,
        **outcome.context,
    }
    if outcome.provider_result is not None:
        from app.services.payment.provider_refunds import emit_provider_refund_side_effects

        result = outcome.provider_result
        await emit_provider_refund_side_effects(db, result, outcome.payment_method)
        context.update(debited_kopeks=result.debited_kopeks, shortfall_kopeks=result.shortfall_kopeks)
    elif outcome.kind in (KIND_DIRECT_PURCHASE, KIND_BALANCE_KEPT):
        from app.services.referral_withdrawal_service import referral_withdrawal_service

        await referral_withdrawal_service.notify_remembered_auto_rejections(db)
    elif outcome.kind == KIND_GUEST and outcome.guest_token:
        from app.database.models import GuestPurchase

        guest_purchase_id = await db.scalar(select(GuestPurchase.id).where(GuestPurchase.token == outcome.guest_token))
        if guest_purchase_id is not None:
            await _annul_guest_tickets(db, guest_purchase_id)
        context['guest_purchase_id'] = guest_purchase_id
    _alert(outcome.kind, **context)


async def _annul_guest_tickets(db: AsyncSession, guest_purchase_id: int) -> None:
    """Билеты гостевой покупки — отдельной транзакцией, без блокировок пользователя.

    Сбой не теряется молча: тревога «билеты не аннулированы» уходит админам.
    """
    from app.services.raffle.annul import annul_for_guest_purchase

    try:
        await annul_for_guest_purchase(db, guest_purchase_id, reason='payment_refund')
        await db.commit()
    except Exception as error:
        await db.rollback()
        logger.warning('Билеты гостевой покупки не аннулированы', guest_purchase_id=guest_purchase_id, error=str(error))
        from app.config import settings
        from app.localization.texts import get_texts

        alert_logger.error(
            get_texts(settings.DEFAULT_LANGUAGE)
            .t('RAFFLE_ADMIN_ANNUL_FAILED')
            .format(transaction_id=guest_purchase_id),
            guest_purchase_id=guest_purchase_id,
        )
