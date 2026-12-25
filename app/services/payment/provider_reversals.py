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
KIND_ANOMALY = 'anomaly'
KIND_AFTER_REPORTED_REFUND = 'after_reported_refund'
KIND_FAILED = 'failed'
KIND_BEFORE_ACTIVATION = 'before_activation'
KIND_BEFORE_ACTIVATION_BLOCKED = 'before_activation_blocked'
KIND_GUEST_BLOCKED = 'guest_blocked'

_ALERT_KEYS = {
    KIND_DEBITED: 'PAYMENT_REVERSAL_ALERT_DEBITED',
    KIND_SHORTFALL: 'PAYMENT_REVERSAL_ALERT_SHORTFALL',
    KIND_DIRECT_PURCHASE: 'PAYMENT_REVERSAL_ALERT_DIRECT_PURCHASE',
    KIND_BALANCE_KEPT: 'PAYMENT_REVERSAL_ALERT_BALANCE_KEPT',
    KIND_GUEST: 'PAYMENT_REVERSAL_ALERT_GUEST',
    KIND_BEFORE_PAID: 'PAYMENT_REVERSAL_ALERT_BEFORE_PAID',
    KIND_REVIEW: 'PAYMENT_REVERSAL_ALERT_REVIEW',
    KIND_UNVERIFIED: 'PAYMENT_REVERSAL_ALERT_UNVERIFIED',
    KIND_ANOMALY: 'PAYMENT_REVERSAL_ALERT_ANOMALY',
    KIND_AFTER_REPORTED_REFUND: 'PAYMENT_REVERSAL_ALERT_AFTER_REPORTED_REFUND',
    KIND_FAILED: 'PAYMENT_REVERSAL_ALERT_FAILED',
    KIND_BEFORE_ACTIVATION: 'PAYMENT_REVERSAL_ALERT_BEFORE_ACTIVATION',
    KIND_BEFORE_ACTIVATION_BLOCKED: 'PAYMENT_REVERSAL_ALERT_BEFORE_ACTIVATION_BLOCKED',
    KIND_GUEST_BLOCKED: 'PAYMENT_REVERSAL_ALERT_GUEST_BLOCKED',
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
    context: dict[str, Any] = field(default_factory=dict)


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
    guest_remaining_kopeks: int = 0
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
    """Учитывает операцию возврата/чарджбэка. Без commit; ``None`` — уже учтена или нечего.

    Ключ операции учитывается только вместе с деньгами и наградами. Возврат до
    зачисления ключ не расходует: платёж помечается (поздний «оплачен» не зачислит), а
    если зачисление всё же случилось раньше, повтор того же возврата сторнирует награды.
    """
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
    outcome = ReversalOutcome(
        kind=KIND_REVIEW,
        provider=reversal.provider,
        status=reversal.status,
        payment_id=getattr(payment, 'id', None),
        user_id=getattr(payment, 'user_id', None),
        reversed_kopeks=delta,
    )
    if reversal.context:
        outcome.context.update(reversal.context)
    if delta <= 0:
        keys[reversal.key] = 0
        state.update(keys=keys, last_status=reversal.status)
        _store_state(payment, state)
        return None

    transaction_id = getattr(payment, 'transaction_id', None)
    guest_token = _guest_purchase_token(payment) if transaction_id is None else None
    if transaction_id is None and guest_token is None:
        # Возврат до зачисления: деньги у плательщика, поздний «оплачен» не зачисляется.
        # Ключ не расходуется — повтор после зачисления сторнирует награды.
        state['before_paid'] = True
        pending = dict(state.get('before_paid_keys') or {})
        if reversal.key in pending:
            _store_state(payment, state)
            return None
        pending[reversal.key] = delta
        state.update(before_paid_keys=pending, last_status=reversal.status)
        _store_state(payment, state)
        outcome.kind = KIND_BEFORE_PAID
        outcome.context['partial'] = delta < payment_amount
        return outcome

    keys[reversal.key] = delta
    state.update(keys=keys, total=done + delta, last_status=reversal.status)
    _store_state(payment, state)

    if transaction_id is None:
        await _guest_reversal(db, outcome, guest_token, delta=delta, refunded_total=done + delta)
        return outcome

    source = await db.scalar(
        select(Transaction).where(Transaction.id == transaction_id).execution_options(populate_existing=True)
    )
    if source is None:
        outcome.kind = KIND_ANOMALY
        outcome.context['reason'] = 'source_transaction_missing'
        return outcome
    if source.type == TransactionType.DEPOSIT.value and reversal.debit_balance:
        from app.services.payment.provider_refunds import apply_provider_refund

        result = await apply_provider_refund(
            db,
            user_id=source.user_id,
            payment_method=reversal.payment_method,
            # Строка платежа в ключе: у шлюза ключ операции уникален только внутри платежа.
            refund_external_id=f'{reversal.provider}_refund:{getattr(payment, "id", "")}:{reversal.key}'[:255],
            refund_kopeks=delta,
            description=f'Возврат платежа {reversal.provider} #{getattr(payment, "id", "")}',
            source_transaction_id=source.id,
        )
        outcome.payment_method = reversal.payment_method
        if not result.applied:
            # Такая операция по ЭТОМУ платежу уже записана, а отметки в платеже нет:
            # ничего не списано — разбор вручную, не «баланс списан».
            outcome.kind = KIND_ANOMALY
            outcome.context['reason'] = 'refund_already_recorded'
            return outcome
        outcome.provider_result = result
        outcome.kind = KIND_SHORTFALL if result.shortfall_kopeks else KIND_DEBITED
        return outcome

    from app.services.payment_refund_share import reverse_rewards_for_refund

    await reverse_rewards_for_refund(db, source.id, delta)
    outcome.kind = KIND_DIRECT_PURCHASE if source.type != TransactionType.DEPOSIT.value else KIND_BALANCE_KEPT
    return outcome


async def _guest_reversal(
    db: AsyncSession, outcome: ReversalOutcome, guest_token: str, *, delta: int, refunded_total: int
) -> None:
    """Гостевая покупка: доля возврата пишется в покупку, награды — по её транзакции или остатку.

    * Покупка на лендинге (не подарок) пишет SUBSCRIPTION_PAYMENT с ``external_id =
      purchase.payment_id`` при активации: если она уже есть — сторно доли комиссии и билетов,
      как у прямой оплаты; если ещё нет — доля остаётся в ``purchase.refunded_kopeks`` и
      транзакция активации создаётся сразу с ней (без наград за возвращённое).
    * Подарок транзакции не пишет — его билеты пересчитываются по остатку после commit, а
      начисление по нему считает остаток.
    """
    from app.database.models import GuestPurchase
    from app.services.guest_purchase_service import _resolve_payment_method

    purchase = await db.scalar(
        select(GuestPurchase)
        .where(GuestPurchase.token == guest_token)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    outcome.kind = KIND_GUEST
    if purchase is None:
        outcome.context['reason'] = 'guest_purchase_missing'
        return
    amount = abs(int(purchase.amount_kopeks or 0))
    purchase.refunded_kopeks = min(amount, max(int(purchase.refunded_kopeks or 0), refunded_total))
    outcome.context['guest_purchase_id'] = purchase.id
    from app.services.guest_purchase_service import refuse_if_refunded

    # Решение владельца: возвращённая целиком невыданная покупка или подарок больше не
    # активируется (FAILED, из очередей повтора и «ожидает активации»); выданное не трогаем.
    # Та же блокировка строки, что у выдачи: исход гонки с активацией — ровно один.
    if refuse_if_refunded(purchase):
        outcome.context['activation_blocked'] = True
    if not purchase.is_gift:
        source_id = None
        method = _resolve_payment_method(purchase.payment_method)
        if purchase.payment_id and method is not None:
            source_id = await db.scalar(
                select(Transaction.id).where(
                    Transaction.external_id == purchase.payment_id,
                    Transaction.payment_method == method.value,
                    Transaction.type == TransactionType.SUBSCRIPTION_PAYMENT.value,
                )
            )
        if source_id is None:
            # Ещё не активирована: наград нет, доля записана в покупку.
            outcome.context['before_activation'] = True
            outcome.kind = (
                KIND_BEFORE_ACTIVATION_BLOCKED if outcome.context.get('activation_blocked') else KIND_BEFORE_ACTIVATION
            )
            return
        from app.services.payment_refund_share import lock_source_for_refund, reverse_rewards_for_refund

        await lock_source_for_refund(db, source_id)
        await reverse_rewards_for_refund(db, source_id, delta)
        outcome.kind = KIND_DIRECT_PURCHASE
        return
    outcome.guest_purchase_id = purchase.id
    outcome.guest_remaining_kopeks = max(amount - purchase.refunded_kopeks, 0)


async def reverse_guest_refund(
    db: AsyncSession,
    payment: Any,
    *,
    provider: str,
    payment_method: PaymentMethod,
    key: str,
    refund_kopeks: int | None = None,
    cumulative_kopeks: int | None = None,
) -> bool:
    """Возврат гостевой покупки шлюзами с отдельным путём возврата (YooKassa, Heleket, …).

    ``True`` — это гостевая покупка без транзакции пополнения, возврат учтён (баланс не
    списывается: денег на балансе не было), закоммичено, тревога отправлена.
    """
    if getattr(payment, 'transaction_id', None) is not None or _guest_purchase_token(payment) is None:
        return False
    model = type(payment)
    locked = await db.scalar(
        select(model).where(model.id == payment.id).with_for_update().execution_options(populate_existing=True)
    )
    if locked is None:
        return False
    outcome = await apply_reversal(
        db,
        locked,
        Reversal(
            provider=provider,
            payment_method=payment_method,
            status='refund',
            key=key,
            amount_kopeks=refund_kopeks,
            cumulative_kopeks=cumulative_kopeks,
        ),
        payment_amount_kopeks=int(locked.amount_kopeks),
    )
    await db.commit()
    await after_reversal_commit(db, outcome)
    return True


def mark_review(
    payment: Any,
    *,
    provider: str,
    status: str,
    money_returned: bool = True,
    event_key: str | None = None,
    **context: Any,
) -> ReversalOutcome | None:
    """Статус сохранён, деньги и награды не тронуты (сумма не подтверждена, спор открыт).

    ``money_returned`` — деньги точно вернулись плательщику (сумма неизвестна); у
    гостевого подарка тогда аннулируются его билеты. Для открытого спора — ``False``.
    Тревожит один раз на событие: ``event_key`` (id операции шлюза) или статус. Без commit.
    """
    state = _state(payment)
    seen = list(state.get('reviewed') or [])
    marker = event_key or status
    if marker in seen:
        return None
    seen.append(marker)
    if status not in seen:
        # Статус пишется всегда: по нему видно, что такой возврат уже сообщён (RollyPay:
        # предупреждение на последующем чарджбэке), а повтор без id не тревожит второй раз.
        seen.append(status)
    state['reviewed'] = seen
    if money_returned and not getattr(payment, 'is_paid', False) and getattr(payment, 'transaction_id', None) is None:
        # Возврат до зачисления: поздний «оплачен» деньги уже не зачислит.
        state['before_paid'] = True
    _store_state(payment, state)
    guest_token = None
    if money_returned and getattr(payment, 'transaction_id', None) is None:
        guest_token = _guest_purchase_token(payment)
    return ReversalOutcome(
        kind=KIND_REVIEW,
        provider=provider,
        status=status,
        payment_id=getattr(payment, 'id', None),
        user_id=getattr(payment, 'user_id', None),
        guest_token=guest_token,
        context=context,
    )


def event_key_from(payload: Any, *fields: str) -> str | None:
    """Ключ события для тревоги, если шлюз прислал id операции (иначе — тревога по статусу)."""
    if not isinstance(payload, dict):
        return None
    for name in fields:
        value = payload.get(name)
        if value not in (None, ''):
            return f'{name}:{value}'
    return None


def alert_review(provider: str, *, status: str, **context: Any) -> None:
    """Статус сохранён, деньги и награды не тронуты — для строк без ``metadata_json``."""
    _alert(KIND_REVIEW, provider=provider, status=status, **context)


def alert_failed(provider: str, *, status: str, **context: Any) -> None:
    """Обработка возврата упала: ничего не менялось, ответ не-200 — шлюз повторит доставку."""
    _alert(KIND_FAILED, provider=provider, status=status, **context)


def alert_unverified(provider: str, *, status: str, **context: Any) -> None:
    """Уведомление не подтверждено API шлюза: ничего не менялось, шлюз повторит."""
    _alert(KIND_UNVERIFIED, provider=provider, status=status, **context)


def _alert(kind: str, **context: Any) -> None:
    from app.config import settings
    from app.localization.texts import get_texts

    alert_logger.error(get_texts(settings.DEFAULT_LANGUAGE).t(_ALERT_KEYS[kind]), alert_kind=kind, **context)


async def after_reversal_commit(db: AsyncSession, outcome: ReversalOutcome | None) -> None:
    """После commit: события транзакции возврата, уведомления о сторно, билеты подарка, тревога."""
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
    elif outcome.kind == KIND_GUEST and outcome.guest_purchase_id is not None:
        # Подарок: билеты по остатку покупки (0 — все).
        await _annul_guest_tickets(db, outcome.guest_purchase_id, remaining_kopeks=outcome.guest_remaining_kopeks)
        context['guest_purchase_id'] = outcome.guest_purchase_id
    elif outcome.kind == KIND_REVIEW and outcome.guest_token:
        # Возврат подарка с неизвестной суммой: билеты подарка аннулируются целиком;
        # покупка на лендинге (не подарок) — только тревога, как пополнения.
        from app.database.models import GuestPurchase

        purchase = await db.scalar(select(GuestPurchase).where(GuestPurchase.token == outcome.guest_token))
        if purchase is not None and purchase.is_gift:
            await _annul_guest_tickets(db, purchase.id, remaining_kopeks=0)
            context['guest_purchase_id'] = purchase.id
            outcome.kind = KIND_GUEST
    _alert(_alert_kind(outcome), **context)


def _alert_kind(outcome: ReversalOutcome) -> str:
    if outcome.kind == KIND_GUEST and outcome.context.get('activation_blocked'):
        return KIND_GUEST_BLOCKED
    if outcome.context.get('refund_reported_earlier') and outcome.kind in (
        KIND_DEBITED,
        KIND_SHORTFALL,
        KIND_DIRECT_PURCHASE,
        KIND_BALANCE_KEPT,
    ):
        return KIND_AFTER_REPORTED_REFUND
    return outcome.kind


async def _annul_guest_tickets(db: AsyncSession, guest_purchase_id: int, *, remaining_kopeks: int = 0) -> None:
    """Билеты подарка — отдельной транзакцией, без блокировок пользователя.

    ``remaining_kopeks`` > 0 — частичный возврат: билеты по остатку. Сбой не теряется
    молча: тревога «билеты не аннулированы» уходит админам.
    """
    from app.services.raffle.annul import annul_for_guest_purchase

    try:
        await annul_for_guest_purchase(
            db, guest_purchase_id, reason='payment_refund', remaining_kopeks=remaining_kopeks or None
        )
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
