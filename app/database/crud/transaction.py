from datetime import UTC, datetime, timedelta

import structlog
from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.database.local_date import as_date, local_date_expr
from app.database.models import PaymentMethod, Transaction, TransactionType, User, WithdrawalRequest
from app.utils.timezone import local_day_bounds, local_day_start, local_month_start


logger = structlog.get_logger(__name__)

# Реальные платёжные методы для подсчёта дохода.
#
# Выводим из enum, а не перечисляем руками: раньше список хардкодился, и каждый
# новый шлюз надо было не забыть добавить — Jupiter/Donut/Lava забыли, и их выручка
# выпадала из ВСЕХ отчётов (сводка, по методам, партнёрка, ежедневный отчёт, webapi).
# Теперь новый шлюз попадает в статистику автоматически.
#
# Исключаем только НЕ-шлюзовые значения enum:
#   MANUAL  — админские пополнения (считаются отдельной строкой, не как доход шлюза);
#   BALANCE — оплата с баланса (иначе двойной счёт: деньги уже учтены при пополнении).
# Все остальные значения PaymentMethod — реальные платёжные шлюзы.
_NON_GATEWAY_METHODS = frozenset(
    {
        PaymentMethod.MANUAL.value,
        PaymentMethod.BALANCE.value,
    }
)
# Удалённые интеграции остаются только в финансовой классификации: иначе
# обновление кода задним числом уменьшит выручку по проведённым транзакциям.
# Это не реестр доступных способов оплаты, создавать платежи по нему нельзя.
RETIRED_GATEWAY_METHODS = ('paypear',)
REAL_PAYMENT_METHODS = [m.value for m in PaymentMethod if m.value not in _NON_GATEWAY_METHODS] + list(
    RETIRED_GATEWAY_METHODS
)


# ── Доп. услуги (докупка трафика / устройств) ──────────────────────────────────
#
# Допы переиспользуют тип SUBSCRIPTION_PAYMENT, поэтому отличить их от настоящих
# продаж/продлений можно только по тексту описания. Описания — захардкоженные
# литералы в местах покупки (НЕ через texts.t), поэтому подстроки стабильны для
# любого языка интерфейса. Держим их единым списком, чтобы хрупкое сопоставление
# жило в одном месте, а не дублировалось по эндпоинтам.
#
# ВАЖНО (известное ограничение): если ТАРИФ назван со словом «трафик»/«устройств»,
# обычная покупка/продление такого тарифа ложно попадёт под фильтр. Надёжное
# решение — отдельный тип/маркер транзакции для допов; пока его нет, фрагильность
# локализована здесь. Английский вариант «Traffic upgrade …» (кабинет) раньше
# выпадал из %трафик% — теперь учтён.
TRAFFIC_ADDON_PATTERNS = ('%трафик%', '%traffic upgrade%')
DEVICE_ADDON_PATTERNS = ('%устройств%',)
ADDON_DESCRIPTION_PATTERNS = (*TRAFFIC_ADDON_PATTERNS, *DEVICE_ADDON_PATTERNS)


def traffic_addon_clause(description_column):
    """SQL-условие: описание транзакции похоже на докупку трафика."""
    return or_(*(description_column.ilike(p) for p in TRAFFIC_ADDON_PATTERNS))


def device_addon_clause(description_column):
    """SQL-условие: описание транзакции похоже на покупку доп. устройств."""
    return or_(*(description_column.ilike(p) for p in DEVICE_ADDON_PATTERNS))


def addon_description_clause(description_column):
    """SQL-условие: транзакция — любой доп (трафик или устройства), не продажа/продление."""
    return or_(*(description_column.ilike(p) for p in ADDON_DESCRIPTION_PATTERNS))


# ── Удержание суммы под заявку на вывод ────────────────────────────────────────
#
# Заявка на вывод при создании списывает сумму транзакцией WITHDRAWAL («Удержание
# под заявку #N»), а при отказе или отмене возвращает её транзакцией REFUND
# («Возврат удержания по заявке #N»). Это внутреннее движение по кошельку, а не
# расход и не возврат платежа: пара «удержание + возврат» в сумме даёт ноль.
# Отчёты, которые суммируют WITHDRAWAL как расход или REFUND как возврат,
# исключают такие пары через подзапросы ниже. Подзапросы без NULL: NOT IN с NULL
# в списке не вернул бы ни одной строки.


def released_hold_transaction_ids(user_id: int | None = None):
    """Удержания по заявкам, сумма которых вернулась на баланс (отказ или отмена)."""
    query = select(WithdrawalRequest.hold_transaction_id).where(
        WithdrawalRequest.hold_transaction_id.is_not(None),
        WithdrawalRequest.release_transaction_id.is_not(None),
    )
    if user_id is not None:
        query = query.where(WithdrawalRequest.user_id == user_id)
    return query


def hold_release_transaction_ids(user_id: int | None = None):
    """Возвраты удержаний по заявкам на вывод (REFUND, не связанный с платежом)."""
    query = select(WithdrawalRequest.release_transaction_id).where(
        WithdrawalRequest.release_transaction_id.is_not(None)
    )
    if user_id is not None:
        query = query.where(WithdrawalRequest.user_id == user_id)
    return query


async def create_transaction(
    db: AsyncSession,
    user_id: int,
    type: TransactionType,
    amount_kopeks: int,
    description: str,
    payment_method: PaymentMethod | None = None,
    external_id: str | None = None,
    is_completed: bool = True,
    created_at: datetime | None = None,
    *,
    commit: bool = True,
    refunded_kopeks: int = 0,
) -> Transaction:
    # ``refunded_kopeks`` — уже возвращённая провайдером доля (покупка на лендинге, возвращённая
    # до активации): комиссия и билеты сразу считаются по остатку.
    # SUBSCRIPTION_PAYMENT / GIFT_PAYMENT — always store as negative (debit from user balance)
    # Keep original for downstream consumers (events, contests)
    stored_amount = (
        -amount_kopeks
        if type in (TransactionType.SUBSCRIPTION_PAYMENT, TransactionType.GIFT_PAYMENT) and amount_kopeks > 0
        else amount_kopeks
    )

    # Default payment_method to BALANCE for subscription/gift payments from bot (not landing)
    # to avoid double-counting with DEPOSIT in revenue calculations
    if payment_method is None and type in (TransactionType.SUBSCRIPTION_PAYMENT, TransactionType.GIFT_PAYMENT):
        payment_method = PaymentMethod.BALANCE

    transaction = Transaction(
        user_id=user_id,
        type=type.value,
        amount_kopeks=stored_amount,
        description=description,
        payment_method=payment_method.value if payment_method else None,
        external_id=external_id,
        is_completed=is_completed,
        completed_at=datetime.now(UTC) if is_completed else None,
        refunded_kopeks=max(0, min(int(refunded_kopeks or 0), abs(int(stored_amount)))),
        **({'created_at': created_at} if created_at else {}),
    )

    db.add(transaction)
    if commit:
        await db.commit()
    else:
        await db.flush()
    await db.refresh(transaction)

    logger.info(
        '💳 Создана транзакция',
        type_value=type.value,
        amount_kopeks=stored_amount / 100,
        user_id=user_id,
    )

    # Side-effects skipped when commit=False to preserve caller's transaction atomicity.
    # Callers using commit=False should call emit_transaction_side_effects() after their own db.commit().
    if commit:
        try:
            from app.services.event_emitter import event_emitter

            await event_emitter.emit(
                'payment.completed' if type == TransactionType.DEPOSIT else 'transaction.created',
                {
                    'transaction_id': transaction.id,
                    'user_id': user_id,
                    'type': type.value,
                    'amount_kopeks': abs(amount_kopeks),
                    'amount_rubles': abs(amount_kopeks) / 100,
                    'payment_method': payment_method.value if payment_method else None,
                    'external_id': external_id,
                    'is_completed': is_completed,
                    'description': description,
                },
                db=db,
            )
        except Exception as error:
            logger.warning('Failed to emit transaction event', error=error)

        try:
            from app.services.promo_group_assignment import (
                maybe_assign_promo_group_by_total_spent,
            )

            await maybe_assign_promo_group_by_total_spent(db, user_id)
        except Exception as exc:
            logger.warning('Не удалось проверить автовыдачу промогруппы для пользователя', user_id=user_id, exc=exc)
        if type == TransactionType.SUBSCRIPTION_PAYMENT and is_completed:
            try:
                from app.services.referral_contest_service import referral_contest_service

                await referral_contest_service.on_subscription_payment(
                    db,
                    user_id,
                    abs(amount_kopeks),
                )
            except Exception as exc:
                logger.debug('Не удалось записать событие конкурса для пользователя', user_id=user_id, exc=exc)

            # Yandex.Metrika offline conversion — central chokepoint.
            # Every completed SUBSCRIPTION_PAYMENT (cabinet, bot handlers, guest,
            # stars, trial→paid conversion, autopay/recurring, IAP, webhooks)
            # passes through here, so the purchase event fires exactly once per
            # paid purchase. Background task with its own DB session; no-ops when
            # the service is disabled or no CID is stored.
            try:
                from app.services import yandex_offline_conv_service as yandex_conv

                yandex_conv.spawn_bg(yandex_conv.fire_purchase_bg(user_id, abs(amount_kopeks)))
            except Exception as exc:
                logger.debug('Не удалось отправить Yandex purchase для пользователя', user_id=user_id, exc=exc)

        # Розыгрыши: билеты за реальные платежи. Своя фоновая сессия, сбой не влияет на платёж.
        try:
            from app.services.raffle.accrual import notify_real_payment

            notify_real_payment(transaction)
        except Exception as exc:
            logger.warning('Хук розыгрыша не сработал', transaction_id=transaction.id, exc=exc)

    return transaction


async def emit_transaction_side_effects(
    db: AsyncSession,
    transaction: Transaction,
    *,
    amount_kopeks: int,
    user_id: int,
    type: TransactionType,
    payment_method: PaymentMethod | None = None,
    external_id: str | None = None,
    is_completed: bool = True,
    description: str = '',
) -> None:
    """Fire side-effects that were deferred when create_transaction(commit=False) was used.

    Call this AFTER db.commit() to emit events and run promo checks.
    """
    try:
        from app.services.event_emitter import event_emitter

        await event_emitter.emit(
            'payment.completed' if type == TransactionType.DEPOSIT else 'transaction.created',
            {
                'transaction_id': transaction.id,
                'user_id': user_id,
                'type': type.value,
                'amount_kopeks': abs(amount_kopeks),
                'amount_rubles': abs(amount_kopeks) / 100,
                'payment_method': payment_method.value if payment_method else None,
                'external_id': external_id,
                'is_completed': is_completed,
                'description': description,
            },
            db=db,
        )
    except Exception as error:
        logger.warning('Failed to emit deferred transaction event', error=error)

    try:
        from app.services.promo_group_assignment import (
            maybe_assign_promo_group_by_total_spent,
        )

        await maybe_assign_promo_group_by_total_spent(db, user_id)
    except Exception as exc:
        logger.warning('Не удалось проверить автовыдачу промогруппы для пользователя', user_id=user_id, exc=exc)

    if type == TransactionType.SUBSCRIPTION_PAYMENT and is_completed:
        try:
            from app.services.referral_contest_service import referral_contest_service

            await referral_contest_service.on_subscription_payment(
                db,
                user_id,
                abs(amount_kopeks),
            )
        except Exception as exc:
            logger.debug('Не удалось записать событие конкурса для пользователя', user_id=user_id, exc=exc)

        # Yandex.Metrika offline conversion — central chokepoint (deferred path
        # for create_transaction(commit=False) callers). Fires the purchase event
        # exactly once per completed SUBSCRIPTION_PAYMENT. Background task with
        # its own DB session; no-ops when disabled or no CID stored.
        try:
            from app.services import yandex_offline_conv_service as yandex_conv

            yandex_conv.spawn_bg(yandex_conv.fire_purchase_bg(user_id, abs(amount_kopeks)))
        except Exception as exc:
            logger.debug('Не удалось отправить Yandex purchase для пользователя', user_id=user_id, exc=exc)

    # Розыгрыши: билеты считаются по сохранённой строке (abs(amount_kopeks) провайдерской
    # части), а не по сумме события — смешанная оплата не даёт билетов за доплату с баланса.
    try:
        from app.services.raffle.accrual import notify_real_payment

        notify_real_payment(transaction)
    except Exception as exc:
        logger.warning('Хук розыгрыша не сработал', exc=exc)


async def get_transaction_by_id(db: AsyncSession, transaction_id: int) -> Transaction | None:
    result = await db.execute(
        select(Transaction).options(selectinload(Transaction.user)).where(Transaction.id == transaction_id)
    )
    return result.scalar_one_or_none()


async def get_transaction_by_external_id(
    db: AsyncSession, external_id: str, payment_method: PaymentMethod
) -> Transaction | None:
    result = await db.execute(
        select(Transaction).where(
            and_(Transaction.external_id == external_id, Transaction.payment_method == payment_method.value)
        )
    )
    return result.scalar_one_or_none()


async def get_user_transactions(db: AsyncSession, user_id: int, limit: int = 50, offset: int = 0) -> list[Transaction]:
    result = await db.execute(
        select(Transaction)
        .where(Transaction.user_id == user_id)
        .order_by(Transaction.created_at.desc())
        .offset(offset)
        .limit(limit)
    )
    return result.scalars().all()


async def get_user_transactions_count(
    db: AsyncSession, user_id: int, transaction_type: TransactionType | None = None
) -> int:
    query = select(func.count(Transaction.id)).where(Transaction.user_id == user_id)

    if transaction_type:
        query = query.where(Transaction.type == transaction_type.value)

    result = await db.execute(query)
    return result.scalar()


async def mark_transaction_reversed(db: AsyncSession, transaction: Transaction | None) -> None:
    """Mark a charge as reversed in the caller's transaction (no commit).

    Call it next to the REFUND that returns the money, before the same commit.
    A reversed charge is no longer completed, so it stops counting as spent
    (``get_user_total_spent_kopeks``: promo-group thresholds, revenue stats):
    otherwise every charge-then-refund cycle inflated the total.
    """
    if transaction is None:
        return
    transaction.is_completed = False
    transaction.completed_at = None
    db.add(transaction)


async def get_user_total_spent_kopeks(db: AsyncSession, user_id: int) -> int:
    """Sum of personal spending for promo group auto-assignment.

    Only counts completed SUBSCRIPTION_PAYMENT (user's own subscriptions), so
    it is net of refunds: a refunded charge is marked reversed
    (``mark_transaction_reversed``) in the same commit as its REFUND.
    GIFT_PAYMENT is excluded — buying a gift for someone else is not personal spending.
    """
    result = await db.execute(
        select(func.coalesce(func.sum(func.abs(Transaction.amount_kopeks)), 0)).where(
            and_(
                Transaction.user_id == user_id,
                Transaction.is_completed.is_(True),
                Transaction.type == TransactionType.SUBSCRIPTION_PAYMENT.value,
            )
        )
    )
    return int(result.scalar_one())


async def get_last_subscription_payment_at(db: AsyncSession, user_id: int) -> datetime | None:
    """Когда человек последний раз платил за подписку (завершённая оплата подписки).

    Нужна панельной сверке: пока с оплаты не прошло двух суток, более ранняя дата
    из панели считается устаревшим снимком, а не правкой оператора.
    """
    result = await db.execute(
        select(func.max(Transaction.created_at)).where(
            and_(
                Transaction.user_id == user_id,
                Transaction.is_completed.is_(True),
                Transaction.type == TransactionType.SUBSCRIPTION_PAYMENT.value,
            )
        )
    )
    value = result.scalar_one_or_none()
    # Не дата (пустая выборка, чужой драйвер, подменённая сессия в тестах) —
    # оплаты не было: сторож оплаченного срока молчит, панель — истина как раньше.
    if not isinstance(value, datetime):
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value


async def complete_transaction(db: AsyncSession, transaction: Transaction) -> Transaction:
    transaction.is_completed = True
    transaction.completed_at = datetime.now(UTC)

    await db.commit()
    await db.refresh(transaction)

    logger.info('✅ Транзакция завершена', transaction_id=transaction.id)

    try:
        from app.services.promo_group_assignment import (
            maybe_assign_promo_group_by_total_spent,
        )

        await maybe_assign_promo_group_by_total_spent(db, transaction.user_id)
    except Exception as exc:
        logger.warning(
            'Не удалось проверить автовыдачу промогруппы для пользователя', user_id=transaction.user_id, exc=exc
        )

    return transaction


async def get_pending_transactions(db: AsyncSession) -> list[Transaction]:
    result = await db.execute(
        select(Transaction)
        .options(selectinload(Transaction.user))
        .where(Transaction.is_completed == False)
        .order_by(Transaction.created_at)
    )
    return result.scalars().all()


async def get_transactions_statistics(
    db: AsyncSession, start_date: datetime | None = None, end_date: datetime | None = None
) -> dict:
    if not start_date:
        start_date = local_month_start()
    if not end_date:
        end_date = datetime.now(UTC)

    # Доход считаем по реальным платежам + прямые покупки подписок (лендинги)
    income_result = await db.execute(
        select(func.coalesce(func.sum(func.abs(Transaction.amount_kopeks)), 0)).where(
            and_(
                Transaction.type.in_([TransactionType.DEPOSIT.value, TransactionType.SUBSCRIPTION_PAYMENT.value]),
                Transaction.is_completed == True,
                Transaction.created_at >= start_date,
                Transaction.created_at <= end_date,
                Transaction.payment_method.in_(REAL_PAYMENT_METHODS),
            )
        )
    )
    total_income = income_result.scalar()

    expenses_result = await db.execute(
        select(func.coalesce(func.sum(func.abs(Transaction.amount_kopeks)), 0)).where(
            and_(
                Transaction.type == TransactionType.WITHDRAWAL.value,
                Transaction.is_completed == True,
                Transaction.created_at >= start_date,
                Transaction.created_at <= end_date,
                Transaction.id.not_in(released_hold_transaction_ids()),
                # Списание с методом «баланс» — трата пользователя внутри сервиса
                # (спин колеса за эквивалент Stars), а не расход: деньги не ушли.
                or_(
                    Transaction.payment_method.is_(None),
                    Transaction.payment_method != PaymentMethod.BALANCE.value,
                ),
            )
        )
    )
    total_expenses = expenses_result.scalar()

    subscription_income_result = await db.execute(
        select(func.coalesce(func.sum(func.abs(Transaction.amount_kopeks)), 0)).where(
            and_(
                Transaction.type == TransactionType.SUBSCRIPTION_PAYMENT.value,
                Transaction.is_completed == True,
                Transaction.created_at >= start_date,
                Transaction.created_at <= end_date,
            )
        )
    )
    subscription_income = subscription_income_result.scalar()

    transactions_count_result = await db.execute(
        select(
            Transaction.type,
            func.count(Transaction.id).label('count'),
            func.coalesce(func.sum(func.abs(Transaction.amount_kopeks)), 0).label('total_amount'),
        )
        .where(
            and_(
                Transaction.is_completed == True,
                Transaction.created_at >= start_date,
                Transaction.created_at <= end_date,
            )
        )
        .group_by(Transaction.type)
    )
    transactions_by_type = {
        row.type: {'count': row.count, 'amount': row.total_amount} for row in transactions_count_result
    }

    payment_methods_result = await db.execute(
        select(
            Transaction.payment_method,
            func.count(Transaction.id).label('count'),
            func.coalesce(func.sum(func.abs(Transaction.amount_kopeks)), 0).label('total_amount'),
        )
        .where(
            and_(
                Transaction.type.in_([TransactionType.DEPOSIT.value, TransactionType.SUBSCRIPTION_PAYMENT.value]),
                Transaction.is_completed == True,
                Transaction.created_at >= start_date,
                Transaction.created_at <= end_date,
            )
        )
        .group_by(Transaction.payment_method)
    )
    payment_methods = {
        row.payment_method: {'count': row.count, 'amount': row.total_amount} for row in payment_methods_result
    }

    # «Сегодня» — календарный день settings.TIMEZONE, границы в UTC (#3136).
    today_start, today_end = local_day_bounds()
    today_result = await db.execute(
        select(func.count(Transaction.id)).where(
            and_(
                Transaction.is_completed == True,
                Transaction.created_at >= today_start,
                Transaction.created_at < today_end,
            )
        )
    )
    transactions_today = today_result.scalar()

    # Доход за сегодня — реальные платежи + прямые покупки подписок (лендинги)
    today_income_result = await db.execute(
        select(func.coalesce(func.sum(func.abs(Transaction.amount_kopeks)), 0)).where(
            and_(
                Transaction.type.in_([TransactionType.DEPOSIT.value, TransactionType.SUBSCRIPTION_PAYMENT.value]),
                Transaction.is_completed == True,
                Transaction.created_at >= today_start,
                Transaction.created_at < today_end,
                Transaction.payment_method.in_(REAL_PAYMENT_METHODS),
            )
        )
    )
    income_today = today_income_result.scalar()

    return {
        'period': {'start_date': start_date, 'end_date': end_date},
        'totals': {
            'income_kopeks': total_income,
            'expenses_kopeks': total_expenses,
            'profit_kopeks': total_income - total_expenses,
            'subscription_income_kopeks': subscription_income,
        },
        'today': {'transactions_count': transactions_today, 'income_kopeks': income_today},
        'by_type': transactions_by_type,
        'by_payment_method': payment_methods,
    }


async def get_revenue_by_period(db: AsyncSession, days: int = 30) -> list[dict]:
    """Доход по календарным дням settings.TIMEZONE за последние ``days`` дней, включая сегодня.

    Реальные платежи + прямые покупки подписок (лендинги). ``date`` в строках —
    всегда ``date``, на любой БД.
    """
    start_date = local_day_start(days_back=max(days, 1) - 1)
    day = local_date_expr(Transaction.created_at, db)

    result = await db.execute(
        select(
            day.label('date'),
            func.coalesce(func.sum(func.abs(Transaction.amount_kopeks)), 0).label('amount'),
        )
        .where(
            and_(
                Transaction.type.in_([TransactionType.DEPOSIT.value, TransactionType.SUBSCRIPTION_PAYMENT.value]),
                Transaction.is_completed == True,
                Transaction.created_at >= start_date,
                Transaction.payment_method.in_(REAL_PAYMENT_METHODS),
            )
        )
        .group_by(day)
        .order_by(day)
    )

    return [{'date': as_date(row.date), 'amount_kopeks': row.amount} for row in result]


async def find_tribute_transactions_by_payment_id(
    db: AsyncSession, payment_id: str, user_telegram_id: int | None = None
) -> list[Transaction]:
    query = select(Transaction).options(selectinload(Transaction.user))

    conditions = [
        Transaction.external_id == f'donation_{payment_id}',
        Transaction.external_id == payment_id,
        Transaction.external_id.like(f'%{payment_id}%'),
    ]

    query = query.where(and_(Transaction.payment_method == PaymentMethod.TRIBUTE.value, or_(*conditions)))

    if user_telegram_id:
        from app.database.models import User

        query = query.join(User).where(User.telegram_id == user_telegram_id)

    result = await db.execute(query.order_by(Transaction.created_at.desc()))
    return result.scalars().all()


async def check_tribute_payment_duplicate(
    db: AsyncSession, payment_id: str, amount_kopeks: int, user_telegram_id: int
) -> Transaction | None:
    cutoff_time = datetime.now(UTC) - timedelta(hours=24)

    exact_external_id = f'donation_{payment_id}'

    query = (
        select(Transaction)
        .options(selectinload(Transaction.user))
        .where(
            and_(
                Transaction.payment_method == PaymentMethod.TRIBUTE.value,
                Transaction.external_id == exact_external_id,
                Transaction.amount_kopeks == amount_kopeks,
                Transaction.is_completed == True,
                Transaction.created_at >= cutoff_time,
            )
        )
        .join(User)
        .where(User.telegram_id == user_telegram_id)
    )

    result = await db.execute(query)
    transaction = result.scalar_one_or_none()

    if transaction:
        logger.info('🔍 Найден дубликат платежа в течение 24ч', transaction_id=transaction.id)

    return transaction


async def create_unique_tribute_transaction(
    db: AsyncSession, user_id: int, payment_id: str, amount_kopeks: int, description: str
) -> tuple[Transaction, bool]:
    """Create a Tribute deposit transaction idempotently.

    Returns ``(transaction, created)``. When ``created`` is False the payment was
    already processed (a replayed webhook) and the caller MUST NOT credit the balance
    again.

    Без коммита (flush) — вызывающий коммитит транзакцию вместе с зачислением
    и после коммита вызывает ``emit_transaction_side_effects``.
    """
    external_id = f'donation_{payment_id}'

    existing = await get_transaction_by_external_id(db, external_id, PaymentMethod.TRIBUTE)

    if existing:
        # Synthesized fallback ids (``tribute_<tg>_<amount>``) are NOT unique per payment,
        # so a user legitimately repeating a same-amount donation must still be credited —
        # keep the disambiguating suffix for those only. A real Tribute event id is unique,
        # so a collision there means a replayed webhook: stay idempotent and do not
        # double-credit. (The previous unconditional timestamped suffix defeated the
        # uq_transaction_external_id_method constraint and credited again on every replay
        # delivered after the 24h dedup window.)
        if not str(payment_id).startswith('tribute_'):
            logger.info(
                'Tribute: повторный webhook с тем же payment_id — идемпотентно, начисление пропускаем',
                external_id=external_id,
                transaction_id=existing.id,
            )
            return existing, False

        timestamp = int(datetime.now(UTC).timestamp())
        external_id = f'donation_{payment_id}_{amount_kopeks}_{timestamp}'

        logger.info('Создан уникальный external_id для fallback payment_id', external_id=external_id)

    transaction = await create_transaction(
        db=db,
        user_id=user_id,
        type=TransactionType.DEPOSIT,
        amount_kopeks=amount_kopeks,
        description=description,
        payment_method=PaymentMethod.TRIBUTE,
        external_id=external_id,
        is_completed=True,
        commit=False,
    )
    return transaction, True
