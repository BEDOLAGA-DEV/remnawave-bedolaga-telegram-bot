"""Реферальная комиссия с пополнения: зачисление со ссылкой на источник и сторно.

Зачисление: деньги на баланс, транзакция ``REFERRAL_REWARD`` и строка
``referral_earnings`` с ``source_transaction_id`` (пополнение приглашённого)
фиксируются одним commit. Раньше это были два коммита, и при сбое между ними
деньги оставались без строки ledger'а.

Зачисление с оспоренного платежа не проходит: источник проверяется под
``FOR SHARE`` до блокировки получателя — тот же порядок «транзакция → пользователь»,
что у пометки «оспорено».

Сторно: когда пополнение возвращено провайдером или оспорено админом, начисления
с этого пополнения помечаются ``reversed_at`` и больше не входят ни в «заработано»,
ни в сумму, доступную к выводу. С кошелька получателя списывается
``min(сумма начислений, текущий баланс)`` транзакцией «Сторно комиссии по платежу
#N» (``external_id = referral_reversal:N``) — баланс в минус не уходит. Если
баланса не хватает, а у получателя есть заявка на вывод в ожидании, заявка
отклоняется автоматически и её удержание возвращается на баланс до списания:
удержанные деньги не уходят из-под сторно. Уведомления об отказе — после commit
(``ReferralWithdrawalService.notify_auto_rejected``).

Возврат сторно (провайдер отменил возврат платежа): начисления снова действуют, а
списанное сторно возвращается транзакцией «Возврат сторно комиссии по платежу #N»
(``external_id = referral_restore:N``).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import structlog
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database.models import (
    PaymentMethod,
    ReferralEarning,
    ReferralRewardType,
    Transaction,
    TransactionType,
    User,
    WithdrawalRequest,
    WithdrawalRequestStatus,
)


if TYPE_CHECKING:
    from app.services.payment_refund_share import RefundShare


logger = structlog.get_logger(__name__)

# Почему начисление сторнировано (referral_earnings.reversal_reason).
REVERSAL_REASON_PAYMENT_REFUND = 'payment_refund'
REVERSAL_REASON_PAYMENT_DISPUTED = 'payment_disputed'

# external_id транзакций сторно и его возврата: связывает их с платежом-источником.
REVERSAL_EXTERNAL_ID_PREFIX = 'referral_reversal:'
RESTORE_EXTERNAL_ID_PREFIX = 'referral_restore:'


def reversal_external_id(source_transaction_id: int) -> str:
    return f'{REVERSAL_EXTERNAL_ID_PREFIX}{source_transaction_id}'


def restore_external_id(source_transaction_id: int) -> str:
    return f'{RESTORE_EXTERNAL_ID_PREFIX}{source_transaction_id}'


async def is_payment_disputed(db: AsyncSession, transaction_id: int | None) -> bool:
    """Платёж-источник помечен оспоренным (без блокировки)."""
    if transaction_id is None:
        return False
    disputed_at = await db.scalar(select(Transaction.disputed_at).where(Transaction.id == transaction_id))
    return disputed_at is not None


async def is_test_payment_transaction(db: AsyncSession, transaction_id: int | None) -> bool:
    """Провайдер пометил платёж тестовым — по тем же признакам, что передают обработчики платежей."""
    if transaction_id is None:
        return False
    from app.database.models import (
        AnorePayment,
        AppleTransaction,
        CisPayPayment,
        CloudPaymentsPayment,
        LolzteamPayment,
        TabPayPayment,
        YooKassaPayment,
    )

    checks = (
        select(YooKassaPayment.id).where(
            YooKassaPayment.transaction_id == transaction_id, YooKassaPayment.test_mode.is_(True)
        ),
        select(CloudPaymentsPayment.id).where(
            CloudPaymentsPayment.transaction_id == transaction_id, CloudPaymentsPayment.test_mode.is_(True)
        ),
        select(CisPayPayment.id).where(
            CisPayPayment.transaction_id == transaction_id, CisPayPayment.is_sandbox.is_(True)
        ),
        select(AnorePayment.id).where(AnorePayment.transaction_id == transaction_id, AnorePayment.is_test.is_(True)),
        select(TabPayPayment.id).where(TabPayPayment.transaction_id == transaction_id, TabPayPayment.is_test.is_(True)),
        select(LolzteamPayment.id).where(
            LolzteamPayment.transaction_id == transaction_id, LolzteamPayment.is_test.is_(True)
        ),
        select(AppleTransaction.id).where(
            AppleTransaction.transaction_id_fk == transaction_id, AppleTransaction.environment == 'Sandbox'
        ),
    )
    for check in checks:
        if await db.scalar(check.limit(1)) is not None:
            return True
    return False


class SourcePaymentDisputedError(RuntimeError):
    """Платёж-источник оспорен: награду с него не начисляем."""


class SourcePaymentRefundedError(RuntimeError):
    """Платёж-источник возвращён целиком: награду с него не начисляем."""


REFUSED_DISPUTED = 'disputed'
REFUSED_REFUNDED = 'refunded'


@dataclass(frozen=True)
class CommissionCredit:
    """Итог зачисления награды. Истинен, если деньги зачислены.

    ``credited_kopeks`` — сколько реально зачислено (после частичного возврата —
    остаток); уведомления и счётчики берут эту сумму, а не запрошенную.
    ``refused`` — ожидаемый отказ (платёж оспорен или возвращён целиком): это не
    ошибка, вызывающий не пишет её в журнал ошибок.
    """

    credited_kopeks: int = 0
    refused: str | None = None

    def __bool__(self) -> bool:
        return self.credited_kopeks > 0


async def is_payment_fully_refunded(db: AsyncSession, transaction_id: int | None) -> bool:
    """Платёж-источник возвращён целиком (без блокировки)."""
    if transaction_id is None:
        return False
    row = (
        await db.execute(
            select(Transaction.amount_kopeks, Transaction.refunded_kopeks).where(Transaction.id == transaction_id)
        )
    ).first()
    if row is None:
        return False
    original = abs(int(row.amount_kopeks or 0))
    return original > 0 and int(row.refunded_kopeks or 0) >= original


async def credit_referral_commission(
    db: AsyncSession,
    *,
    recipient: User,
    referral_id: int,
    amount_kopeks: int,
    description: str,
    reason: str,
    campaign_id: int | None,
    source_transaction_id: int | None,
    level: int = 1,
) -> CommissionCredit:
    """Зачисляет реферальную награду деньгами и пишет строку ledger'а одним commit.

    Возвращает ``CommissionCredit``: ложный, если зачислить не удалось — тогда
    откатывается всё, ни денег, ни строки. С оспоренного или целиком возвращённого
    платежа-источника не начисляется (``refused``). Если платёж уже частично возвращён
    (``refunded_kopeks``), зачисляется только остаток награды, а возвращённая доля
    пишется сразу сторнированной строкой: последующие частичные возвраты считают
    долю от всей награды и не сторнируют её второй раз. События транзакции уходят
    после commit.
    """
    from app.database.crud.referral import create_referral_earning
    from app.database.crud.transaction import create_transaction, emit_transaction_side_effects
    from app.database.crud.user import lock_user_for_update

    if amount_kopeks <= 0:
        return CommissionCredit()

    reward_kopeks = amount_kopeks
    refunded_part = 0
    try:
        if source_transaction_id is not None:
            # FOR SHARE до блокировки получателя: тот же порядок, что у пометки
            # «оспорено» и возврата (транзакция → пользователи), и те ждут этого
            # зачисления. Доля возврата читается под той же блокировкой.
            source = (
                await db.execute(
                    select(Transaction.disputed_at, Transaction.amount_kopeks, Transaction.refunded_kopeks)
                    .where(Transaction.id == source_transaction_id)
                    .with_for_update(read=True)
                )
            ).first()
            if source is not None and source.disputed_at is not None:
                raise SourcePaymentDisputedError(source_transaction_id)
            if source is not None and int(source.refunded_kopeks or 0) > 0:
                from app.services.payment_refund_share import RefundShare

                share = RefundShare(int(source.refunded_kopeks), abs(int(source.amount_kopeks or 0)))
                refunded_part = share.part_of(reward_kopeks)
                if share.is_full or refunded_part >= reward_kopeks:
                    raise SourcePaymentRefundedError(source_transaction_id)
                amount_kopeks = reward_kopeks - refunded_part
        locked = await lock_user_for_update(db, recipient)
        locked.balance_kopeks += amount_kopeks
        locked.updated_at = datetime.now(UTC)
        transaction = await create_transaction(
            db,
            user_id=locked.id,
            type=TransactionType.REFERRAL_REWARD,
            amount_kopeks=amount_kopeks,
            description=description,
            commit=False,
        )
        await create_referral_earning(
            db,
            user_id=locked.id,
            referral_id=referral_id,
            amount_kopeks=amount_kopeks,
            reason=reason,
            campaign_id=campaign_id,
            reward_type=ReferralRewardType.MONEY.value,
            level=level,
            source_transaction_id=source_transaction_id,
            commit=False,
        )
        if refunded_part > 0:
            # Возвращённая доля — сразу сторнированной строкой, без денег.
            now = datetime.now(UTC)
            db.add(
                ReferralEarning(
                    user_id=locked.id,
                    referral_id=referral_id,
                    amount_kopeks=refunded_part,
                    reason=reason,
                    reward_type=ReferralRewardType.MONEY.value,
                    level=level,
                    campaign_id=campaign_id,
                    source_transaction_id=source_transaction_id,
                    reversed_at=now,
                    reversal_reason=REVERSAL_REASON_PAYMENT_REFUND,
                    created_at=now,
                )
            )
            logger.warning(
                'Платёж-источник частично возвращён, реферальная награда начислена за остаток',
                recipient_id=locked.id,
                reward_kopeks=reward_kopeks,
                credited_kopeks=amount_kopeks,
                source_transaction_id=source_transaction_id,
            )
        await db.commit()
    except SourcePaymentRefundedError:
        logger.warning(
            'Платёж-источник возвращён, реферальная награда не начислена',
            recipient_id=getattr(recipient, 'id', None),
            amount_kopeks=reward_kopeks,
            source_transaction_id=source_transaction_id,
        )
        await db.rollback()
        return CommissionCredit(refused=REFUSED_REFUNDED)
    except SourcePaymentDisputedError:
        logger.warning(
            'Платёж-источник оспорен, реферальная награда не начислена',
            recipient_id=getattr(recipient, 'id', None),
            amount_kopeks=amount_kopeks,
            source_transaction_id=source_transaction_id,
        )
        await db.rollback()
        return CommissionCredit(refused=REFUSED_DISPUTED)
    except Exception as error:
        logger.error(
            'Не удалось зачислить реферальную награду, изменения откатаны',
            recipient_id=getattr(recipient, 'id', None),
            amount_kopeks=amount_kopeks,
            source_transaction_id=source_transaction_id,
            error=str(error),
            exc_info=True,
        )
        await db.rollback()
        return CommissionCredit()

    await emit_transaction_side_effects(
        db,
        transaction,
        amount_kopeks=amount_kopeks,
        user_id=transaction.user_id,
        type=TransactionType.REFERRAL_REWARD,
        description=description,
    )
    return CommissionCredit(credited_kopeks=amount_kopeks)


@dataclass
class CommissionReversal:
    """Итог сторно комиссий по одному пополнению."""

    source_transaction_id: int
    earnings_reversed: int = 0
    reversed_kopeks: int = 0
    debited_kopeks: int = 0
    shortfall_kopeks: int = 0
    reversal_transaction_ids: list[int] = field(default_factory=list)
    # Заявки на вывод, отклонённые автоматически (уведомить после commit).
    rejected_request_ids: list[int] = field(default_factory=list)


async def reverse_referral_commissions(
    db: AsyncSession, source_transaction_id: int, *, reason: str, share: RefundShare | None = None
) -> CommissionReversal:
    """Сторнирует денежные реферальные начисления с пополнения ``source_transaction_id``.

    ``share`` — накопленная доля возврата платежа (частичный возврат); ``None`` или
    полная доля — сторно всего, как при оспаривании. При частичной доле у каждого
    получателя сторнировано ``floor(комиссия × возвращено / платёж)`` за все возвраты
    вместе: повтор с той же долей ничего не делает, возвраты, давшие в сумме весь
    платёж, сторнируют ровно 100%. Сторнируемая часть начисления выделяется в
    отдельную строку со ``reversed_at`` (начисления — с самых новых), остаток
    исходной строки продолжает действовать — читатели ``referral_earnings`` видят
    действующую сумму без изменений в запросах.

    Без commit: вызывающий фиксирует сторно вместе со своим изменением (возврат
    платежа, пометка «оспорено»), а после commit вызывает
    ``referral_withdrawal_service.notify_remembered_auto_rejections(db)`` —
    отклонённые заявки запоминаются в сессии.
    Повторный вызов ничего не делает — начисления уже помечены. Награды днями не
    трогаются: дни не выводятся деньгами.

    Блокировки: сначала пользователи-получатели по возрастанию id, затем их заявка
    в ожидании, затем строки начислений — с повторной проверкой ``reversed_at IS
    NULL``, чтобы два конкурентных сторно не списали дважды.
    """
    from app.services.referral_withdrawal_service import AUTO_REJECT_REVERSAL_COMMENT, referral_withdrawal_service

    result = CommissionReversal(source_transaction_id=source_transaction_id)

    money_unreversed = (
        ReferralEarning.source_transaction_id == source_transaction_id,
        ReferralEarning.reversed_at.is_(None),
        ReferralEarning.reward_type == ReferralRewardType.MONEY.value,
        ReferralEarning.amount_kopeks > 0,
    )
    recipient_ids = sorted(
        set((await db.execute(select(ReferralEarning.user_id).where(*money_unreversed))).scalars().all())
    )
    if not recipient_ids:
        return result

    full = share is None or share.is_full
    now = datetime.now(UTC)
    for recipient_id in recipient_ids:
        recipient = await db.scalar(
            select(User).where(User.id == recipient_id).with_for_update().execution_options(populate_existing=True)
        )
        pending_request = None
        if recipient is not None:
            pending_request = await db.scalar(
                select(WithdrawalRequest)
                .where(
                    WithdrawalRequest.user_id == recipient_id,
                    WithdrawalRequest.status == WithdrawalRequestStatus.PENDING.value,
                )
                .order_by(WithdrawalRequest.id)
                .limit(1)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        earnings = (
            (
                await db.execute(
                    select(ReferralEarning)
                    .where(ReferralEarning.user_id == recipient_id, *money_unreversed)
                    .order_by(ReferralEarning.id)
                    .with_for_update()
                    .execution_options(populate_existing=True)
                )
            )
            .scalars()
            .all()
        )
        if not earnings:
            continue

        if full:
            total = sum(int(earning.amount_kopeks or 0) for earning in earnings)
            for earning in earnings:
                earning.reversed_at = now
                earning.reversal_reason = reason
            reversed_count = len(earnings)
        else:
            total, reversed_count = await _reverse_share(db, recipient_id, earnings, share, reason=reason, now=now)
            if total <= 0:
                continue

        debit = 0
        if recipient is not None:
            if pending_request is not None and total > max(int(recipient.balance_kopeks or 0), 0):
                # Баланса не хватает на сторно, а заявка ждёт выплаты: её удержание
                # уже снято с баланса. Отклоняем заявку и возвращаем удержание,
                # чтобы сторно списало и эти деньги.
                if await referral_withdrawal_service.close_pending_request(
                    db,
                    pending_request,
                    recipient,
                    to_status=WithdrawalRequestStatus.REJECTED.value,
                    comment=AUTO_REJECT_REVERSAL_COMMENT,
                    now=now,
                ):
                    result.rejected_request_ids.append(pending_request.id)
            debit = min(total, max(int(recipient.balance_kopeks or 0), 0))
        if debit > 0:
            recipient.balance_kopeks -= debit
            recipient.updated_at = now
            reversal_tx = Transaction(
                user_id=recipient_id,
                type=TransactionType.REFERRAL_REWARD.value,
                amount_kopeks=-debit,
                description=f'Сторно комиссии по платежу #{source_transaction_id}',
                external_id=reversal_external_id(source_transaction_id),
                is_completed=True,
                created_at=now,
                completed_at=now,
            )
            db.add(reversal_tx)
            await db.flush()
            result.reversal_transaction_ids.append(reversal_tx.id)

        result.earnings_reversed += reversed_count
        result.reversed_kopeks += total
        result.debited_kopeks += debit
        result.shortfall_kopeks += total - debit

        logger.warning(
            'Реферальная комиссия сторнирована',
            source_transaction_id=source_transaction_id,
            recipient_id=recipient_id,
            reversal_reason=reason,
            reversed_kopeks=total,
            debited_kopeks=debit,
            shortfall_kopeks=total - debit,
            rejected_request_ids=result.rejected_request_ids,
        )

    referral_withdrawal_service.remember_auto_rejected(
        db, result.rejected_request_ids, source_transaction_id=source_transaction_id
    )
    return result


async def _reverse_share(
    db: AsyncSession,
    recipient_id: int,
    active: list[ReferralEarning],
    share: RefundShare,
    *,
    reason: str,
    now: datetime,
) -> tuple[int, int]:
    """Сторно доли комиссии получателя с одного платежа. Возвращает (сумма, строк сторно).

    Действующие строки уже взяты ``FOR UPDATE``; уже сторнированные — неизменны:
    сторно одного платежа сериализовано блокировкой его строки ``transactions``.
    """
    source_transaction_id = active[0].source_transaction_id
    already = int(
        await db.scalar(
            select(func.coalesce(func.sum(ReferralEarning.amount_kopeks), 0)).where(
                ReferralEarning.user_id == recipient_id,
                ReferralEarning.source_transaction_id == source_transaction_id,
                ReferralEarning.reward_type == ReferralRewardType.MONEY.value,
                ReferralEarning.amount_kopeks > 0,
                ReferralEarning.reversed_at.is_not(None),
            )
        )
        or 0
    )
    commission = already + sum(int(earning.amount_kopeks or 0) for earning in active)
    delta = share.part_of(commission) - already
    if delta <= 0:
        return 0, 0

    left = delta
    rows = 0
    for earning in sorted(active, key=lambda item: item.id, reverse=True):
        if left <= 0:
            break
        amount = int(earning.amount_kopeks or 0)
        if amount <= left:
            earning.reversed_at = now
            earning.reversal_reason = reason
            left -= amount
        else:
            earning.amount_kopeks = amount - left
            db.add(
                ReferralEarning(
                    user_id=earning.user_id,
                    referral_id=earning.referral_id,
                    amount_kopeks=left,
                    reason=earning.reason,
                    reward_type=earning.reward_type,
                    level=earning.level,
                    days_granted=0,
                    tariff_id=earning.tariff_id,
                    referral_transaction_id=earning.referral_transaction_id,
                    source_transaction_id=earning.source_transaction_id,
                    campaign_id=earning.campaign_id,
                    reversed_at=now,
                    reversal_reason=reason,
                    created_at=earning.created_at,
                )
            )
            left = 0
        rows += 1
    await db.flush()
    return delta, rows


@dataclass
class CommissionRestore:
    """Итог возврата сторно по одному платежу."""

    source_transaction_id: int
    earnings_restored: int = 0
    credited_kopeks: int = 0


async def restore_referral_commissions(
    db: AsyncSession, source_transaction_id: int, *, reason: str = REVERSAL_REASON_PAYMENT_REFUND
) -> CommissionRestore:
    """Отменяет сторно комиссий с платежа ``source_transaction_id`` (провайдер отменил возврат).

    Начисления, сторнированные по ``reason``, снова действуют; получателю
    возвращается ровно то, что сторно списало с кошелька (сумма транзакций сторно по
    этому платежу минус уже возвращённое). Без commit, повторный вызов ничего не
    делает. Заявки, отклонённые при сторно, не восстанавливаются. Платёж,
    оспоренный админом, остаётся оспоренным: его сторно не отменяется.
    """
    result = CommissionRestore(source_transaction_id=source_transaction_id)
    if await is_payment_disputed(db, source_transaction_id):
        logger.warning('Платёж оспорен, сторно комиссий не отменяется', source_transaction_id=source_transaction_id)
        return result
    reversed_money = (
        ReferralEarning.source_transaction_id == source_transaction_id,
        ReferralEarning.reversed_at.is_not(None),
        ReferralEarning.reversal_reason == reason,
        ReferralEarning.reward_type == ReferralRewardType.MONEY.value,
        ReferralEarning.amount_kopeks > 0,
    )
    recipient_ids = sorted(
        set((await db.execute(select(ReferralEarning.user_id).where(*reversed_money))).scalars().all())
    )
    if not recipient_ids:
        return result

    now = datetime.now(UTC)
    for recipient_id in recipient_ids:
        recipient = await db.scalar(
            select(User).where(User.id == recipient_id).with_for_update().execution_options(populate_existing=True)
        )
        earnings = (
            (
                await db.execute(
                    select(ReferralEarning)
                    .where(ReferralEarning.user_id == recipient_id, *reversed_money)
                    .order_by(ReferralEarning.id)
                    .with_for_update()
                    .execution_options(populate_existing=True)
                )
            )
            .scalars()
            .all()
        )
        if not earnings or recipient is None:
            continue

        moved = (
            await db.execute(
                select(Transaction.external_id, Transaction.amount_kopeks).where(
                    Transaction.user_id == recipient_id,
                    Transaction.type == TransactionType.REFERRAL_REWARD.value,
                    Transaction.external_id.in_(
                        (reversal_external_id(source_transaction_id), restore_external_id(source_transaction_id))
                    ),
                )
            )
        ).all()
        debited = sum(
            -int(amount) for external_id, amount in moved if external_id.startswith(REVERSAL_EXTERNAL_ID_PREFIX)
        )
        returned = sum(
            int(amount) for external_id, amount in moved if external_id.startswith(RESTORE_EXTERNAL_ID_PREFIX)
        )
        credit = max(0, debited - returned)

        for earning in earnings:
            earning.reversed_at = None
            earning.reversal_reason = None
        if credit > 0:
            recipient.balance_kopeks += credit
            recipient.updated_at = now
            db.add(
                Transaction(
                    user_id=recipient_id,
                    type=TransactionType.REFERRAL_REWARD.value,
                    amount_kopeks=credit,
                    description=f'Возврат сторно комиссии по платежу #{source_transaction_id}',
                    external_id=restore_external_id(source_transaction_id),
                    is_completed=True,
                    created_at=now,
                    completed_at=now,
                )
            )
            await db.flush()

        result.earnings_restored += len(earnings)
        result.credited_kopeks += credit
        logger.warning(
            'Сторно реферальной комиссии отменено',
            source_transaction_id=source_transaction_id,
            recipient_id=recipient_id,
            earnings_restored=len(earnings),
            credited_kopeks=credit,
        )

    return result


@dataclass
class DisputeOutcome:
    transaction: Transaction
    already_disputed: bool
    reversal: CommissionReversal


class DepositNotFoundError(LookupError):
    pass


class NotADepositError(ValueError):
    """Транзакция — не внешний платёж: оспаривать нечего."""


def is_disputable_payment(transaction: Transaction) -> bool:
    """Оспорить можно внешний платёж: пополнение или прямую оплату подписки у провайдера.

    Прямая покупка подписки (YooKassa, Stars) пишет ``SUBSCRIPTION_PAYMENT`` с методом
    провайдера, и с неё тоже начисляется комиссия. Покупка с баланса — нет.
    """
    if transaction.type == TransactionType.DEPOSIT.value:
        return True
    return transaction.type == TransactionType.SUBSCRIPTION_PAYMENT.value and transaction.payment_method not in (
        None,
        '',
        PaymentMethod.BALANCE.value,
        PaymentMethod.MANUAL.value,
    )


async def mark_deposit_disputed(
    db: AsyncSession, transaction_id: int, *, user_id: int | None = None, reason: str | None = None
) -> DisputeOutcome:
    """Помечает внешний платёж оспоренным и сторнирует комиссии с него, одним commit.

    Повторная пометка не меняет дату (``already_disputed=True``), но догоняет сторно
    начислений, появившихся после первой пометки. Баланс самого плательщика не
    трогается: его админ корректирует отдельно, если нужно. Уведомления об
    автоматически отклонённых заявках на вывод уходят после commit.

    ``FOR NO KEY UPDATE``: меняются только неключевые колонки, и блокировка не
    конфликтует с проверкой внешнего ключа при записи начисления с этого платежа.
    """
    from app.services.referral_withdrawal_service import referral_withdrawal_service

    transaction = await db.scalar(
        select(Transaction)
        .where(Transaction.id == transaction_id)
        .with_for_update(key_share=True)
        .execution_options(populate_existing=True)
    )
    if transaction is None or (user_id is not None and transaction.user_id != user_id):
        raise DepositNotFoundError(transaction_id)
    if not is_disputable_payment(transaction):
        raise NotADepositError(transaction_id)

    already_disputed = transaction.disputed_at is not None
    reversal = await reverse_referral_commissions(db, transaction_id, reason=REVERSAL_REASON_PAYMENT_DISPUTED)
    if not already_disputed:
        transaction.disputed_at = datetime.now(UTC)
        transaction.dispute_reason = reason
    # Билеты розыгрышей за оспоренный платёж аннулируются в том же commit
    # (SAVEPOINT: сбой модуля розыгрышей не мешает пометке). Порядок блокировок:
    # строка транзакции уже взята выше, дальше розыгрыши FOR SHARE.
    from app.services.raffle.annul import safe_annul_for_transaction

    await safe_annul_for_transaction(db, transaction_id, reason='payment_disputed')
    await db.commit()
    await referral_withdrawal_service.notify_remembered_auto_rejections(db)
    if already_disputed:
        return DisputeOutcome(transaction=transaction, already_disputed=True, reversal=reversal)

    logger.warning(
        'Пополнение помечено оспоренным',
        transaction_id=transaction_id,
        payer_id=transaction.user_id,
        earnings_reversed=reversal.earnings_reversed,
        reversed_kopeks=reversal.reversed_kopeks,
        debited_kopeks=reversal.debited_kopeks,
        shortfall_kopeks=reversal.shortfall_kopeks,
    )
    return DisputeOutcome(transaction=transaction, already_disputed=False, reversal=reversal)
