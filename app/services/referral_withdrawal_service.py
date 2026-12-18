"""
Сервис для обработки запросов на вывод реферального баланса
с анализом на подозрительную активность (отмывание денег).
"""

import html
import json
import re
from datetime import UTC, datetime, timedelta

import structlog
from sqlalchemy import case, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.database.crud.transaction import released_hold_transaction_ids
from app.database.models import (
    ReferralEarning,
    Transaction,
    TransactionType,
    User,
    WithdrawalRequest,
    WithdrawalRequestStatus,
)
from app.localization.texts import get_texts
from app.services.referral_withdrawal_ledger import (
    TEST_EARNING_REASON,  # тестовое начисление админа: видно в статистике, к выводу не идёт
    compute_referral_ledger,
)


logger = structlog.get_logger(__name__)

# Машиночитаемый ответ approve_request: риск заявки не ниже порога, нужно явное
# подтверждение админа (бот — вторая кнопка, кабинет — confirm_risk=true).
RISK_CONFIRMATION_REQUIRED = 'risk_confirmation_required'

# Ответы cancel_request (кабинет переводит их в 404 и 400).
CANCEL_NOT_FOUND = 'Заявка не найдена'
CANCEL_NOT_PENDING = 'Можно отменить только заявку в ожидании'
ALREADY_PROCESSED = 'Заявка уже обработана'

# Комментарии заявок, решённых без админа.
AUTO_REJECT_REVERSAL_COMMENT = 'Отклонена автоматически: сторно реферального начисления'
AUTO_CANCEL_CLEANUP_COMMENT = 'Отменена автоматически: очистка данных пользователя'
AUTO_CANCEL_MERGE_COMMENT = 'Отменена автоматически: объединение аккаунтов'

# Заявки, отклонённые сторно в этой сессии БД: уведомления уходят после commit.
_AUTO_REJECTED_SESSION_KEY = 'referral_withdrawal_auto_rejected'


_WITHDRAWAL_DETAIL_KEYS = {
    'LOW': 'ADMIN_WITHDRAWAL_DETAIL_LOW',
    'MEDIUM': 'ADMIN_WITHDRAWAL_DETAIL_MEDIUM',
    'HIGH': 'ADMIN_WITHDRAWAL_DETAIL_HIGH',
    'CRITICAL': 'ADMIN_WITHDRAWAL_DETAIL_CRITICAL',
    '🔴 РЕКОМЕНДУЕТСЯ ОТКЛОНИТЬ': 'ADMIN_WITHDRAWAL_DETAIL_REJECT',
    '🟠 ТРЕБУЕТ ПРОВЕРКИ': 'ADMIN_WITHDRAWAL_DETAIL_REVIEW_HIGH',
    '🟡 Рекомендуется проверить': 'ADMIN_WITHDRAWAL_DETAIL_REVIEW',
    '🟢 Можно одобрить': 'ADMIN_WITHDRAWAL_DETAIL_APPROVE',
    '🔴 Нет рефералов, но есть реферальный доход!': 'ADMIN_WITHDRAWAL_DETAIL_NO_REFERRALS',
    '⚠️ Весь доход от одного реферала': 'ADMIN_WITHDRAWAL_DETAIL_SINGLE_REFERRAL',
    'Заявка не найдена': 'ADMIN_WITHDRAWAL_DETAIL_NOT_FOUND',
    'Заявка уже обработана': 'ADMIN_WITHDRAWAL_DETAIL_PROCESSED',
    'Пользователь не найден': 'ADMIN_WITHDRAWAL_DETAIL_USER_NOT_FOUND',
}
_WITHDRAWAL_DETAIL_PATTERNS = [
    (
        '🔴\\ Пополнил\\ (?P<v0>-?\\d+(?:\\.\\d+)?)₽,\\ но\\ ничего\\ не\\ покупал!',
        'ADMIN_WITHDRAWAL_DETAIL_NO_PURCHASES',
        '🔴 Пополнил {v0}₽, но ничего не покупал!',
    ),
    (
        '🟠\\ Пополнил\\ (?P<v0>-?\\d+(?:\\.\\d+)?)₽,\\ потратил\\ только\\ (?P<v1>-?\\d+(?:\\.\\d+)?)₽',
        'ADMIN_WITHDRAWAL_DETAIL_LOW_SPENDING',
        '🟠 Пополнил {v0}₽, потратил только {v1}₽',
    ),
    ('(?P<v0>-?\\d+(?:\\.\\d+)?)\\ пополнений/мес', 'ADMIN_WITHDRAWAL_DETAIL_TOPUP_COUNT', '{v0} пополнений/мес'),
    ('сумма\\ (?P<v0>-?\\d+(?:\\.\\d+)?)₽', 'ADMIN_WITHDRAWAL_DETAIL_TOPUP_AMOUNT', 'сумма {v0}₽'),
    (
        '⚠️\\ Подозрительная\\ активность\\ у\\ (?P<v0>-?\\d+(?:\\.\\d+)?)\\ реферала\\(ов\\)',
        'ADMIN_WITHDRAWAL_DETAIL_SUSPICIOUS',
        '⚠️ Подозрительная активность у {v0} реферала(ов)',
    ),
    (
        '⚠️\\ (?P<v0>-?\\d+(?:\\.\\d+)?)\\ начислений\\ за\\ неделю\\ \\((?P<v1>-?\\d+(?:\\.\\d+)?)₽\\)',
        'ADMIN_WITHDRAWAL_DETAIL_RECENT',
        '⚠️ {v0} начислений за неделю ({v1}₽)',
    ),
    (
        'Недостаточно\\ средств\\ на\\ балансе\\.\\ Баланс:\\ (?P<v0>-?\\d+(?:\\.\\d+)?)₽',
        'ADMIN_WITHDRAWAL_DETAIL_INSUFFICIENT',
        'Недостаточно средств на балансе. Баланс: {v0}₽',
    ),
    (
        'Сумма\\ заявки\\ больше\\ доступного\\ к\\ выводу:\\ (?P<v0>-?\\d+(?:\\.\\d+)?)₽\\.\\ Отклоните\\ заявку',
        'ADMIN_WITHDRAWAL_DETAIL_EXCEEDS_AVAILABLE',
        'Сумма заявки больше доступного к выводу: {v0}₽. Отклоните заявку',
    ),
]


def localize_withdrawal_detail(value: str, language: str = 'ru') -> str:
    """Translate only the service's closed vocabulary, preserving unknown details."""
    texts = get_texts(language)
    if key := _WITHDRAWAL_DETAIL_KEYS.get(value):
        return texts.t(key, value)
    for pattern, key, default in _WITHDRAWAL_DETAIL_PATTERNS:
        if match := re.fullmatch(pattern, value):
            return texts.t(key, default).format(**match.groupdict())
    return value


class ReferralWithdrawalService:
    """Сервис для обработки запросов на вывод реферального баланса."""

    # ==================== МЕТОДЫ РАСЧЁТА БАЛАНСОВ ====================

    async def get_total_referral_earnings(self, db: AsyncSession, user_id: int) -> int:
        """
        Получает ОБЩУЮ сумму реферальных начислений (за всё время).
        Сторнированные начисления не входят. Возвращает сумму в копейках.
        """
        result = await db.execute(
            select(func.coalesce(func.sum(ReferralEarning.amount_kopeks), 0)).where(
                ReferralEarning.user_id == user_id, ReferralEarning.reversed_at.is_(None)
            )
        )
        return result.scalar() or 0

    @staticmethod
    def earning_hold_days() -> int:
        """Сколько дней начисление «созревает», прежде чем стать доступным к выводу."""
        return max(0, int(settings.REFERRAL_WITHDRAWAL_EARNING_HOLD_DAYS or 0))

    async def get_withdrawable_earnings(self, db: AsyncSession, user_id: int) -> tuple[int, int]:
        """Начисления, идущие в право на вывод: ``(созревшие, созревающие)``.

        Не входят сторнированные начисления и тестовые начисления админа. Созревающие —
        моложе ``REFERRAL_WITHDRAWAL_EARNING_HOLD_DAYS`` дней: тратить их можно сразу,
        выводить — после созревания.
        """
        conditions = (
            ReferralEarning.user_id == user_id,
            ReferralEarning.reversed_at.is_(None),
            ReferralEarning.reason != TEST_EARNING_REASON,
        )
        hold_days = self.earning_hold_days()
        if hold_days == 0:
            result = await db.execute(
                select(func.coalesce(func.sum(ReferralEarning.amount_kopeks), 0)).where(*conditions)
            )
            return result.scalar() or 0, 0

        cutoff = datetime.now(UTC) - timedelta(days=hold_days)
        is_mature = or_(ReferralEarning.created_at.is_(None), ReferralEarning.created_at <= cutoff)
        result = await db.execute(
            select(
                func.coalesce(func.sum(case((is_mature, ReferralEarning.amount_kopeks), else_=0)), 0),
                func.coalesce(func.sum(case((is_mature, 0), else_=ReferralEarning.amount_kopeks)), 0),
            ).where(*conditions)
        )
        matured, maturing = result.one()
        return int(matured or 0), int(maturing or 0)

    async def get_user_own_deposits(self, db: AsyncSession, user_id: int) -> int:
        """
        Получает сумму собственных пополнений пользователя (НЕ реферальные).
        Фильтрует по payment_method IS NOT NULL — реальные платежи всегда имеют payment_method.
        """
        result = await db.execute(
            select(func.coalesce(func.sum(Transaction.amount_kopeks), 0)).where(
                Transaction.user_id == user_id,
                Transaction.type == TransactionType.DEPOSIT.value,
                Transaction.is_completed == True,
                Transaction.payment_method.isnot(None),
            )
        )
        return result.scalar() or 0

    async def get_user_spending(self, db: AsyncSession, user_id: int) -> int:
        """
        Получает сумму трат пользователя (покупки подписок, сброс трафика и т.д.).
        Удержание по отклонённой или отменённой заявке тратой не считается: сумма вернулась.
        """
        result = await db.execute(
            select(func.coalesce(func.sum(Transaction.amount_kopeks), 0)).where(
                Transaction.user_id == user_id,
                Transaction.type.in_([TransactionType.SUBSCRIPTION_PAYMENT.value, TransactionType.WITHDRAWAL.value]),
                Transaction.is_completed == True,
                Transaction.id.not_in(released_hold_transaction_ids(user_id)),
            )
        )
        return abs(result.scalar() or 0)

    async def get_withdrawn_amount(self, db: AsyncSession, user_id: int) -> int:
        """
        Получает сумму уже выведенных средств (одобренные/выполненные заявки).
        """
        result = await db.execute(
            select(func.coalesce(func.sum(WithdrawalRequest.amount_kopeks), 0)).where(
                WithdrawalRequest.user_id == user_id,
                WithdrawalRequest.status.in_(
                    [WithdrawalRequestStatus.APPROVED.value, WithdrawalRequestStatus.COMPLETED.value]
                ),
            )
        )
        return result.scalar() or 0

    async def get_pending_withdrawal_amounts(
        self, db: AsyncSession, user_id: int, *, excluding_request_id: int | None = None
    ) -> tuple[int, int]:
        """Заявки в ожидании: ``(вся сумма, сумма без удержания)``.

        Удержанная сумма (``held_amount_kopeks``) уже списана с баланса. Без
        удержания — заявки, созданные до его появления: их сумма ещё лежит в кошельке.
        """
        conditions = [
            WithdrawalRequest.user_id == user_id,
            WithdrawalRequest.status == WithdrawalRequestStatus.PENDING.value,
        ]
        if excluding_request_id is not None:
            conditions.append(WithdrawalRequest.id != excluding_request_id)
        result = await db.execute(
            select(
                func.coalesce(func.sum(WithdrawalRequest.amount_kopeks), 0),
                func.coalesce(func.sum(WithdrawalRequest.amount_kopeks - WithdrawalRequest.held_amount_kopeks), 0),
            ).where(*conditions)
        )
        total, unheld = result.one()
        return int(total or 0), max(0, int(unheld or 0))

    async def get_pending_withdrawal_amount(self, db: AsyncSession, user_id: int) -> int:
        """
        Получает сумму заявок в ожидании (заморожено).
        """
        total, _unheld = await self.get_pending_withdrawal_amounts(db, user_id)
        return total

    @staticmethod
    def _empty_stats() -> dict:
        return {
            'total_earned': 0,
            'withdrawable_earned': 0,
            'maturing': 0,
            'earning_hold_days': ReferralWithdrawalService.earning_hold_days(),
            'own_deposits': 0,
            'spending': 0,
            'referral_spent': 0,
            'withdrawn': 0,
            'pending': 0,
            'pending_held': 0,
            'available_referral': 0,
            'available_total': 0,
            'only_referral_mode': settings.REFERRAL_WITHDRAWAL_ONLY_REFERRAL_BALANCE,
        }

    async def get_referral_balance_stats(
        self, db: AsyncSession, user_id: int, *, excluding: WithdrawalRequest | None = None
    ) -> dict:
        """
        Получает полную статистику реферального баланса — единая формула для бота,
        кабинета, проверки при создании заявки и при её одобрении.

        ``excluding`` — заявка в ожидании, которую считать несуществующей: её удержание
        как будто вернулось на баланс. Так одобрение проверяет, покрыта ли сумма заявки
        правом на вывод на момент решения.

        Реферальный остаток считается хронологически (referral_withdrawal_ledger):
        траты берут сначала свои деньги, доступные на момент траты, и только остаток —
        реферальный доход; удержание и вывод берут сначала реферальный доход.
        Право на вывод = созревший остаток − заявки без удержания (сумма с удержанием
        уже вычтена из остатка и из баланса — двойного вычитания нет). Сверху право
        ограничено прежней формулой «созревшие начисления − выведено − в ожидании»:
        хронология может только уменьшить сумму к выводу, но не увеличить.
        Доступно = min(баланс кошелька, право).

        В режиме «весь кошелёк» доступен баланс минус заявки без удержания (созданные
        до появления удержания): их сумма ещё лежит в кошельке.
        """
        total_earned = await self.get_total_referral_earnings(db, user_id)
        withdrawable_earned, _maturing_earned = await self.get_withdrawable_earnings(db, user_id)
        own_deposits = await self.get_user_own_deposits(db, user_id)
        spending = await self.get_user_spending(db, user_id)
        withdrawn = await self.get_withdrawn_amount(db, user_id)
        excluded_id = excluding.id if excluding is not None else None
        pending, pending_unheld = await self.get_pending_withdrawal_amounts(
            db, user_id, excluding_request_id=excluded_id
        )
        ledger = await compute_referral_ledger(
            db, user_id, hold_days=self.earning_hold_days(), excluding_request_id=excluded_id
        )
        maturing = ledger.maturing

        # Текущий баланс кошелька — реальный ограничитель вывода
        user = await db.get(User, user_id)
        user_balance = user.balance_kopeks if user else 0
        if excluding is not None:
            user_balance += int(excluding.held_amount_kopeks or 0)
        user_balance = max(0, user_balance)

        # Сколько реферального дохода ушло на траты (по хронологии)
        referral_spent = min(ledger.spent_from_referral, total_earned)

        # Реферальное право: созревший остаток в кошельке − заявки без удержания,
        # не больше прежней формулы (заработано и созрело − выведено − в ожидании)
        referral_entitlement = max(
            0,
            min(ledger.matured - pending_unheld, withdrawable_earned - withdrawn - pending),
        )

        # Доступный реферальный баланс: мин(кошелёк, реферальное право)
        available_referral = min(user_balance, referral_entitlement)

        if not settings.REFERRAL_WITHDRAWAL_ONLY_REFERRAL_BALANCE:
            available_total = max(0, user_balance - pending_unheld)
        else:
            available_total = available_referral

        return {
            'total_earned': total_earned,  # Всего заработано с рефералов (без сторнированных)
            'withdrawable_earned': withdrawable_earned,  # Из них идёт в право на вывод
            'maturing': maturing,  # Созревает: станет доступно к выводу позже
            'earning_hold_days': self.earning_hold_days(),
            'own_deposits': own_deposits,  # Собственные пополнения
            'spending': spending,  # Потрачено на подписки и пр.
            'referral_spent': referral_spent,  # Сколько реф. баланса потрачено (аналитика)
            'withdrawn': withdrawn,  # Уже выведено
            'pending': pending,  # На рассмотрении
            'pending_held': pending - pending_unheld,  # Из них удержано с баланса
            'available_referral': available_referral,  # Доступно реф. баланса
            'available_total': available_total,  # Всего доступно к выводу
            'only_referral_mode': settings.REFERRAL_WITHDRAWAL_ONLY_REFERRAL_BALANCE,
        }

    async def get_available_for_withdrawal(self, db: AsyncSession, user_id: int) -> int:
        """Получает сумму, доступную для вывода."""
        stats = await self.get_referral_balance_stats(db, user_id)
        return stats['available_total']

    # ==================== ПРОВЕРКИ ====================

    async def get_last_withdrawal_request(self, db: AsyncSession, user_id: int) -> WithdrawalRequest | None:
        """Получает последнюю заявку на вывод пользователя (строки без даты — в конце)."""
        result = await db.execute(
            select(WithdrawalRequest)
            .where(WithdrawalRequest.user_id == user_id)
            .order_by(WithdrawalRequest.created_at.desc().nulls_last(), WithdrawalRequest.id.desc())
            .limit(1)
        )
        return result.scalar_one_or_none()

    async def get_pending_request(self, db: AsyncSession, user_id: int) -> WithdrawalRequest | None:
        """Заявка пользователя в ожидании, если есть (по индексу — не больше одной)."""
        return await db.scalar(
            select(WithdrawalRequest)
            .where(
                WithdrawalRequest.user_id == user_id,
                WithdrawalRequest.status == WithdrawalRequestStatus.PENDING.value,
            )
            .order_by(WithdrawalRequest.id)
            .limit(1)
        )

    async def can_request_withdrawal(
        self, db: AsyncSession, user_id: int, *, stats: dict | None = None
    ) -> tuple[bool, str, dict]:
        """
        Проверяет, может ли пользователь запросить вывод.
        Возвращает (can_request, reason, stats).
        Принимает предвычисленные stats для избежания повторного запроса.
        """
        if not settings.is_referral_withdrawal_enabled():
            return False, 'Функция вывода реферального баланса отключена', self._empty_stats()

        if stats is None:
            stats = await self.get_referral_balance_stats(db, user_id)

        # Любая заявка в ожидании, а не только последняя: после объединения аккаунтов
        # или разбора дублей в ожидании может остаться не самая новая заявка.
        if await self.get_pending_request(db, user_id) is not None:
            return False, 'У вас уже есть активная заявка на рассмотрении', stats

        # Проверяем доступный баланс
        available = stats['available_total']
        min_amount = settings.REFERRAL_WITHDRAWAL_MIN_AMOUNT_KOPEKS

        if available < min_amount:
            return False, f'Минимальная сумма вывода: {min_amount / 100:.0f}₽. Доступно: {available / 100:.0f}₽', stats

        # Проверяем cooldown (пропускаем в тестовом режиме); заявки без даты не учитываются
        if not settings.REFERRAL_WITHDRAWAL_TEST_MODE:
            last_created_at = await db.scalar(
                select(func.max(WithdrawalRequest.created_at)).where(WithdrawalRequest.user_id == user_id)
            )
            if last_created_at is not None:
                if last_created_at.tzinfo is None:
                    last_created_at = last_created_at.replace(tzinfo=UTC)
                cooldown_end = last_created_at + timedelta(days=settings.REFERRAL_WITHDRAWAL_COOLDOWN_DAYS)
                if datetime.now(UTC) < cooldown_end:
                    days_left = (cooldown_end - datetime.now(UTC)).days + 1
                    return False, f'Следующий запрос на вывод будет доступен через {days_left} дн.', stats

        return True, 'OK', stats

    # ==================== АНАЛИЗ НА ОТМЫВАНИЕ ====================

    async def analyze_for_money_laundering(self, db: AsyncSession, user_id: int) -> dict:
        """
        Детальный анализ активности пользователя на предмет отмывания денег.
        """
        analysis = {'risk_score': 0, 'risk_level': 'low', 'recommendation': 'approve', 'flags': [], 'details': {}}

        # Получаем статистику баланса
        balance_stats = await self.get_referral_balance_stats(db, user_id)
        analysis['details']['balance_stats'] = balance_stats

        # 1. ПРОВЕРКА: Пользователь пополнил но не покупал подписки
        own_deposits = balance_stats['own_deposits']
        spending = balance_stats['spending']
        ratio_threshold = settings.REFERRAL_WITHDRAWAL_SUSPICIOUS_NO_PURCHASES_RATIO

        if own_deposits > 0 and spending == 0:
            analysis['risk_score'] += 40
            analysis['flags'].append(f'🔴 Пополнил {own_deposits / 100:.0f}₽, но ничего не покупал!')
        elif own_deposits > spending * ratio_threshold and spending > 0:
            analysis['risk_score'] += 25
            analysis['flags'].append(f'🟠 Пополнил {own_deposits / 100:.0f}₽, потратил только {spending / 100:.0f}₽')

        # 2. Получаем информацию о рефералах
        referrals = await db.execute(select(User).where(User.referred_by_id == user_id))
        referrals_list = referrals.scalars().all()
        referral_count = len(referrals_list)
        analysis['details']['referral_count'] = referral_count

        if referral_count == 0 and balance_stats['total_earned'] > 0:
            analysis['risk_score'] += 50
            analysis['flags'].append('🔴 Нет рефералов, но есть реферальный доход!')

        # 3. Анализ пополнений каждого реферала
        referral_ids = [r.id for r in referrals_list]
        suspicious_referrals = []

        if referral_ids:
            month_ago = datetime.now(UTC) - timedelta(days=30)

            # Одним запросом получаем статистику реальных пополнений всех рефералов за месяц
            # (исключаем промо-бонусы с payment_method=NULL)
            ref_deposits_result = await db.execute(
                select(
                    Transaction.user_id,
                    func.count().label('count'),
                    func.coalesce(func.sum(Transaction.amount_kopeks), 0).label('total'),
                )
                .where(
                    Transaction.user_id.in_(referral_ids),
                    Transaction.type == TransactionType.DEPOSIT.value,
                    Transaction.is_completed == True,
                    Transaction.created_at >= month_ago,
                    Transaction.payment_method.isnot(None),
                )
                .group_by(Transaction.user_id)
            )
            ref_deposit_map = {row.user_id: (row.count, row.total) for row in ref_deposits_result.all()}

            referrals_by_id = {r.id: r for r in referrals_list}
            max_deposits = settings.REFERRAL_WITHDRAWAL_SUSPICIOUS_MAX_DEPOSITS_PER_MONTH
            min_suspicious = settings.REFERRAL_WITHDRAWAL_SUSPICIOUS_MIN_DEPOSIT_KOPEKS

            for ref_id, (deposit_count, deposit_total) in ref_deposit_map.items():
                ref_user = referrals_by_id.get(ref_id)
                ref_name = ref_user.full_name if ref_user else f'ID{ref_id}'

                suspicious_flags = []

                if deposit_count > max_deposits:
                    analysis['risk_score'] += 15
                    suspicious_flags.append(f'{deposit_count} пополнений/мес')

                if deposit_total > min_suspicious:
                    analysis['risk_score'] += 10
                    suspicious_flags.append(f'сумма {deposit_total / 100:.0f}₽')

                if suspicious_flags:
                    suspicious_referrals.append(
                        {
                            'name': ref_name,
                            'deposits_count': deposit_count,
                            'deposits_total': deposit_total,
                            'flags': suspicious_flags,
                        }
                    )

            analysis['details']['suspicious_referrals'] = suspicious_referrals

            if suspicious_referrals:
                analysis['flags'].append(f'⚠️ Подозрительная активность у {len(suspicious_referrals)} реферала(ов)')

            # Общая статистика по рефералам (за всё время, только реальные платежи)
            all_ref_deposits = await db.execute(
                select(
                    func.count(func.distinct(Transaction.user_id)).label('paying_count'),
                    func.count().label('total_deposits'),
                    func.coalesce(func.sum(Transaction.amount_kopeks), 0).label('total_amount'),
                ).where(
                    Transaction.user_id.in_(referral_ids),
                    Transaction.type == TransactionType.DEPOSIT.value,
                    Transaction.is_completed == True,
                    Transaction.payment_method.isnot(None),
                )
            )
            ref_stats = all_ref_deposits.fetchone()
            analysis['details']['referral_deposits'] = {
                'paying_referrals': ref_stats.paying_count,
                'total_deposits': ref_stats.total_deposits,
                'total_amount': ref_stats.total_amount,
            }

            # Проверка: только 1 платящий реферал
            if ref_stats.paying_count == 1 and balance_stats['total_earned'] > 50000:
                analysis['risk_score'] += 20
                analysis['flags'].append('⚠️ Весь доход от одного реферала')

        # 4. Анализ реферальных начислений по типам
        earnings = await db.execute(
            select(
                ReferralEarning.reason,
                func.count().label('count'),
                func.sum(ReferralEarning.amount_kopeks).label('total'),
            )
            .where(ReferralEarning.user_id == user_id)
            .group_by(ReferralEarning.reason)
        )
        earnings_by_reason = {r.reason: {'count': r.count, 'total': r.total} for r in earnings.fetchall()}
        analysis['details']['earnings_by_reason'] = earnings_by_reason

        # 5. Проверка: много начислений за последнюю неделю
        week_ago = datetime.now(UTC) - timedelta(days=7)
        recent_earnings = await db.execute(
            select(func.count(), func.coalesce(func.sum(ReferralEarning.amount_kopeks), 0)).where(
                ReferralEarning.user_id == user_id, ReferralEarning.created_at >= week_ago
            )
        )
        recent_data = recent_earnings.fetchone()
        recent_count, recent_amount = recent_data

        if recent_count > 20:
            analysis['risk_score'] += 15
            analysis['flags'].append(f'⚠️ {recent_count} начислений за неделю ({recent_amount / 100:.0f}₽)')

        analysis['details']['recent_activity'] = {
            'week_earnings_count': recent_count,
            'week_earnings_amount': recent_amount,
        }

        # ==================== ИТОГОВАЯ ОЦЕНКА ====================

        score = analysis['risk_score']

        # Ограничиваем максимум
        score = min(score, 100)
        analysis['risk_score'] = score

        if score >= 70:
            analysis['risk_level'] = 'critical'
            analysis['recommendation'] = 'reject'
            analysis['recommendation_text'] = '🔴 РЕКОМЕНДУЕТСЯ ОТКЛОНИТЬ'
        elif score >= 50:
            analysis['risk_level'] = 'high'
            analysis['recommendation'] = 'review'
            analysis['recommendation_text'] = '🟠 ТРЕБУЕТ ПРОВЕРКИ'
        elif score >= 30:
            analysis['risk_level'] = 'medium'
            analysis['recommendation'] = 'review'
            analysis['recommendation_text'] = '🟡 Рекомендуется проверить'
        else:
            analysis['risk_level'] = 'low'
            analysis['recommendation'] = 'approve'
            analysis['recommendation_text'] = '🟢 Можно одобрить'

        return analysis

    # ==================== СОЗДАНИЕ И УПРАВЛЕНИЕ ЗАЯВКАМИ ====================

    async def create_withdrawal_request(
        self, db: AsyncSession, user_id: int, amount_kopeks: int, payment_details: str
    ) -> tuple[WithdrawalRequest | None, str]:
        """
        Создаёт заявку на вывод с анализом на отмывание и удерживает её сумму.

        Под блокировкой пользователя сумма списывается с баланса транзакцией
        «Удержание под заявку #N» — одним commit с заявкой. Пока заявка ждёт админа,
        потратить удержанное нельзя; отказ или отмена возвращают сумму.
        Возвращает (request, error_message).
        """
        # Блокируем строку пользователя для предотвращения параллельного создания заявок.
        # populate_existing обязателен: объект пользователя мог быть загружен раньше в
        # этой же сессии (авторизация), и без него расчёт шёл бы по устаревшему балансу.
        user = (
            await db.execute(
                select(User).where(User.id == user_id).with_for_update().execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        if user is None:
            return None, 'Пользователь не найден'

        if amount_kopeks <= 0:
            return None, 'Сумма вывода должна быть больше нуля'

        # Проверяем возможность вывода (stats возвращаются для переиспользования)
        can_request, reason, stats = await self.can_request_withdrawal(db, user_id)
        if not can_request:
            return None, reason

        min_amount = settings.REFERRAL_WITHDRAWAL_MIN_AMOUNT_KOPEKS
        if amount_kopeks < min_amount:
            return None, f'Минимальная сумма вывода: {min_amount / 100:.0f}₽'

        available = stats['available_total']

        if amount_kopeks > available or amount_kopeks > user.balance_kopeks:
            return None, f'Недостаточно средств. Доступно: {available / 100:.0f}₽'

        # В режиме "только реф. баланс" проверяем реф. баланс
        if settings.REFERRAL_WITHDRAWAL_ONLY_REFERRAL_BALANCE:
            if amount_kopeks > stats['available_referral']:
                return None, f'Недостаточно реферального баланса. Доступно: {stats["available_referral"] / 100:.0f}₽'

        # Анализируем на отмывание
        analysis = await self.analyze_for_money_laundering(db, user_id)

        # Создаём заявку
        request = WithdrawalRequest(
            user_id=user_id,
            amount_kopeks=amount_kopeks,
            payment_details=payment_details,
            risk_score=analysis['risk_score'],
            risk_analysis=json.dumps(analysis, ensure_ascii=False, default=str),
        )
        db.add(request)

        try:
            # Номер заявки нужен в описании удержания. Вторую заявку на рассмотрении
            # отсекает и частичный уникальный индекс — на случай, если блокировка
            # строки не сработала (SQLite).
            await db.flush()

            now = datetime.now(UTC)
            hold_tx = Transaction(
                user_id=user_id,
                type=TransactionType.WITHDRAWAL.value,
                amount_kopeks=-amount_kopeks,
                description=f'Удержание под заявку #{request.id}',
                is_completed=True,
                completed_at=now,
            )
            db.add(hold_tx)
            user.balance_kopeks -= amount_kopeks
            user.updated_at = now
            await db.flush()
            request.held_amount_kopeks = amount_kopeks
            request.hold_transaction_id = hold_tx.id

            await db.commit()
        except IntegrityError:
            await db.rollback()
            logger.warning('Параллельная заявка на вывод отклонена уникальным индексом', user_id=user_id)
            return None, 'У вас уже есть активная заявка на рассмотрении'

        await db.refresh(request)
        logger.info(
            'Заявка на вывод создана, сумма удержана',
            request_id=request.id,
            user_id=user_id,
            amount_kopeks=amount_kopeks,
            hold_transaction_id=request.hold_transaction_id,
        )
        return request, ''

    async def get_pending_requests(self, db: AsyncSession) -> list[WithdrawalRequest]:
        """Получает все ожидающие заявки на вывод."""
        result = await db.execute(
            select(WithdrawalRequest)
            .where(WithdrawalRequest.status == WithdrawalRequestStatus.PENDING.value)
            .order_by(WithdrawalRequest.created_at.asc())
        )
        return result.scalars().all()

    async def get_all_requests(self, db: AsyncSession, limit: int = 50, offset: int = 0) -> list[WithdrawalRequest]:
        """Получает все заявки на вывод (журнал)."""
        result = await db.execute(
            select(WithdrawalRequest).order_by(WithdrawalRequest.created_at.desc()).limit(limit).offset(offset)
        )
        return result.scalars().all()

    @staticmethod
    def risk_confirm_threshold() -> int:
        """Порог оценки риска, с которого одобрение требует явного подтверждения; 0 — выключено."""
        return max(0, int(settings.REFERRAL_WITHDRAWAL_RISK_CONFIRM_THRESHOLD or 0))

    def requires_risk_confirmation(self, request: WithdrawalRequest) -> bool:
        """Нужно ли явное подтверждение админа, чтобы одобрить заявку.

        Оценивается сохранённый при создании ``risk_score`` — тот же, что админ видит
        в карточке заявки. Пересчёт при одобрении дал бы другое число, чем показано,
        а после удержания баланс в анализе и вовсе уже другой.
        """
        threshold = self.risk_confirm_threshold()
        return threshold > 0 and int(request.risk_score or 0) >= threshold

    @staticmethod
    async def _lock_for_decision(db: AsyncSession, request_id: int) -> tuple[WithdrawalRequest | None, User | None]:
        """Блокирует пользователя, затем заявку — тот же порядок, что при создании.

        populate_existing на обоих select обязателен: заявка или пользователь могли
        быть загружены раньше в этой сессии, и без него проверка статуса и баланса
        шла бы по устаревшему объекту из identity map.

        Владелец читается до блокировки, поэтому после неё сверяется: если заявку
        за это время перенесли на другой аккаунт (объединение), блокировки
        отпускаются (commit без изменений) и последовательность повторяется один
        раз с новым владельцем. Не сошлось и со второго раза — ``(None, None)``.
        """
        for _attempt in range(2):
            user_id = await db.scalar(select(WithdrawalRequest.user_id).where(WithdrawalRequest.id == request_id))
            if user_id is None:
                return None, None
            user = await db.scalar(
                select(User).where(User.id == user_id).with_for_update().execution_options(populate_existing=True)
            )
            request = await db.scalar(
                select(WithdrawalRequest)
                .where(WithdrawalRequest.id == request_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            if request is None or request.user_id == user_id:
                return request, user
            logger.warning(
                'Владелец заявки на вывод сменился до блокировки, повторяем',
                request_id=request_id,
                locked_user_id=user_id,
                owner_id=request.user_id,
            )
            await db.commit()
        return None, None

    @staticmethod
    async def _refuse(db: AsyncSession, error: str) -> tuple[bool, str]:
        """Отказ после блокировки: строки отпускаются до любых сетевых вызовов.

        Сервис к этому моменту ничего не изменил, поэтому транзакция завершается
        commit'ом, а не откатом: откат просрочил бы объекты сессии (пользователь
        бот-хендлера, админ кабинета), и следующее обращение к ним упало бы.
        """
        await db.commit()
        return False, error

    @staticmethod
    async def _transition(
        db: AsyncSession, request: WithdrawalRequest, from_status: str, to_status: str, **values
    ) -> bool:
        """Переход статуса условным UPDATE: проходит ровно у одного из конкурентов."""
        result = await db.execute(
            update(WithdrawalRequest)
            .where(WithdrawalRequest.id == request.id, WithdrawalRequest.status == from_status)
            .values(status=to_status, **values)
        )
        if result.rowcount != 1:
            logger.warning(
                'Заявка на вывод уже обработана конкурентным запросом',
                request_id=request.id,
                from_status=from_status,
                to_status=to_status,
            )
            return False
        return True

    @staticmethod
    async def _release_hold(db: AsyncSession, request: WithdrawalRequest, user: User, now: datetime) -> None:
        """Возвращает удержанную сумму на баланс (отказ или отмена заявки).

        Сумма берётся из ``held_amount_kopeks``: ссылка на транзакцию удержания могла
        обнулиться при удалении транзакций, а сама сумма с баланса уже списана.
        """
        held = int(request.held_amount_kopeks or 0)
        if held <= 0 or request.release_transaction_id is not None:
            return
        release_tx = Transaction(
            user_id=user.id,
            type=TransactionType.REFUND.value,
            amount_kopeks=held,
            description=f'Возврат удержания по заявке #{request.id}',
            is_completed=True,
            created_at=now,
            completed_at=now,
        )
        db.add(release_tx)
        user.balance_kopeks += held
        user.updated_at = now
        await db.flush()
        request.release_transaction_id = release_tx.id

    async def close_pending_request(
        self,
        db: AsyncSession,
        request: WithdrawalRequest,
        user: User,
        *,
        to_status: str,
        comment: str,
        now: datetime | None = None,
    ) -> bool:
        """Закрывает заявку в ожидании без админа и возвращает удержание. Без commit.

        Вызывающий уже держит блокировки пользователя и заявки (порядок User → заявка).
        """
        now = now or datetime.now(UTC)
        if not await self._transition(
            db,
            request,
            WithdrawalRequestStatus.PENDING.value,
            to_status,
            processed_at=now,
            admin_comment=comment,
        ):
            return False
        await self._release_hold(db, request, user, now)
        return True

    async def release_pending_holds(self, db: AsyncSession, user_id: int, *, comment: str) -> list[int]:
        """Отменяет заявки пользователя в ожидании с удержанием и возвращает удержание. Без commit.

        Нужен перед удалением транзакций пользователя: удержание хранится в заявке, и
        его нужно вернуть на баланс до того, как пропадёт история, — иначе заявку без
        истории можно было бы одобрить. Заявки без удержания не трогаются.
        """
        has_held = await db.scalar(
            select(WithdrawalRequest.id)
            .where(
                WithdrawalRequest.user_id == user_id,
                WithdrawalRequest.status == WithdrawalRequestStatus.PENDING.value,
                WithdrawalRequest.held_amount_kopeks > 0,
            )
            .limit(1)
        )
        if has_held is None:
            return []
        user = await db.scalar(
            select(User).where(User.id == user_id).with_for_update().execution_options(populate_existing=True)
        )
        if user is None:
            return []
        requests = (
            (
                await db.execute(
                    select(WithdrawalRequest)
                    .where(
                        WithdrawalRequest.user_id == user_id,
                        WithdrawalRequest.status == WithdrawalRequestStatus.PENDING.value,
                        WithdrawalRequest.held_amount_kopeks > 0,
                    )
                    .order_by(WithdrawalRequest.id)
                    .with_for_update()
                    .execution_options(populate_existing=True)
                )
            )
            .scalars()
            .all()
        )
        closed = []
        for request in requests:
            if await self.close_pending_request(
                db, request, user, to_status=WithdrawalRequestStatus.CANCELLED.value, comment=comment
            ):
                closed.append(request.id)
        if closed:
            logger.warning('Заявки на вывод отменены, удержание возвращено', user_id=user_id, request_ids=closed)
        return closed

    async def available_for_request(self, db: AsyncSession, request: WithdrawalRequest) -> int:
        """Сколько доступно к выводу, если считать заявку несуществующей (её удержание — на балансе)."""
        stats = await self.get_referral_balance_stats(db, request.user_id, excluding=request)
        return int(stats['available_total'])

    async def approve_request(
        self,
        db: AsyncSession,
        request_id: int,
        admin_id: int,
        comment: str | None = None,
        *,
        confirm_risk: bool = False,
    ) -> tuple[bool, str]:
        """
        Одобряет заявку на вывод.

        Под блокировкой заново проверяется, что сумма заявки покрыта правом на вывод
        (с удержанием или без): начисление могло быть сторнировано после создания.
        Сумма заявки с удержанием уже списана при создании — одобрение только меняет
        статус. Заявка, созданная до удержания, списывается здесь, как раньше.
        Заявку с риском не ниже порога одобряет только ``confirm_risk=True``; без него
        возвращается ``(False, RISK_CONFIRMATION_REQUIRED)``.
        Любой отказ завершает транзакцию без изменений: блокировки отпускаются до ответа.
        Возвращает (success, error_message).
        """
        request, user = await self._lock_for_decision(db, request_id)

        if not request:
            return await self._refuse(db, 'Заявка не найдена')

        if request.status != WithdrawalRequestStatus.PENDING.value:
            return await self._refuse(db, ALREADY_PROCESSED)

        if not user:
            return await self._refuse(db, 'Пользователь не найден')

        held = request.is_amount_held
        if not held and user.balance_kopeks < request.amount_kopeks:
            return await self._refuse(db, f'Недостаточно средств на балансе. Баланс: {user.balance_kopeks / 100:.0f}₽')

        available = await self.available_for_request(db, request)
        if request.amount_kopeks > available:
            logger.warning(
                'Сумма заявки на вывод не покрыта правом на вывод',
                request_id=request.id,
                user_id=request.user_id,
                amount_kopeks=request.amount_kopeks,
                available_kopeks=available,
            )
            return await self._refuse(
                db, f'Сумма заявки больше доступного к выводу: {available / 100:.0f}₽. Отклоните заявку'
            )

        if self.requires_risk_confirmation(request):
            if not confirm_risk:
                return await self._refuse(db, RISK_CONFIRMATION_REQUIRED)
            note = (
                f'Одобрено с подтверждением риска {int(request.risk_score or 0)}/100 '
                f'(порог {self.risk_confirm_threshold()})'
            )
            comment = f'{comment}\n{note}' if comment else note

        now = datetime.now(UTC)
        if not await self._transition(
            db,
            request,
            WithdrawalRequestStatus.PENDING.value,
            WithdrawalRequestStatus.APPROVED.value,
            processed_by=admin_id,
            processed_at=now,
            admin_comment=comment,
        ):
            return await self._refuse(db, ALREADY_PROCESSED)

        if not held:
            # Заявка создана до удержания: списываем при одобрении, как раньше.
            user.balance_kopeks -= request.amount_kopeks
            user.updated_at = now
            db.add(
                Transaction(
                    user_id=request.user_id,
                    type=TransactionType.WITHDRAWAL.value,
                    amount_kopeks=-request.amount_kopeks,
                    description=f'Вывод реферального баланса (заявка #{request.id})',
                    is_completed=True,
                    created_at=now,
                    completed_at=now,
                )
            )

        await db.commit()
        return True, ''

    async def reject_request(
        self, db: AsyncSession, request_id: int, admin_id: int, comment: str | None = None
    ) -> tuple[bool, str]:
        """Отклоняет заявку на вывод и возвращает удержанную сумму на баланс."""
        request, user = await self._lock_for_decision(db, request_id)

        if not request:
            return await self._refuse(db, 'Заявка не найдена')

        if request.status != WithdrawalRequestStatus.PENDING.value:
            return await self._refuse(db, ALREADY_PROCESSED)

        if not user:
            return await self._refuse(db, 'Пользователь не найден')

        now = datetime.now(UTC)
        if not await self._transition(
            db,
            request,
            WithdrawalRequestStatus.PENDING.value,
            WithdrawalRequestStatus.REJECTED.value,
            processed_by=admin_id,
            processed_at=now,
            admin_comment=comment,
        ):
            return await self._refuse(db, ALREADY_PROCESSED)

        await self._release_hold(db, request, user, now)
        await db.commit()
        return True, ''

    async def cancel_request(self, db: AsyncSession, request_id: int, user_id: int) -> tuple[bool, str]:
        """Отмена заявки пользователем: только своей и только в ожидании; удержание возвращается."""
        # Владелец проверяется до блокировок: чужой номер заявки не должен
        # блокировать строку другого пользователя даже на мгновение.
        owner_id = await db.scalar(select(WithdrawalRequest.user_id).where(WithdrawalRequest.id == request_id))
        if owner_id is None or owner_id != user_id:
            return False, CANCEL_NOT_FOUND

        request, user = await self._lock_for_decision(db, request_id)

        if not request or request.user_id != user_id or not user:
            return await self._refuse(db, CANCEL_NOT_FOUND)

        if request.status != WithdrawalRequestStatus.PENDING.value:
            return await self._refuse(db, CANCEL_NOT_PENDING)

        now = datetime.now(UTC)
        if not await self._transition(
            db,
            request,
            WithdrawalRequestStatus.PENDING.value,
            WithdrawalRequestStatus.CANCELLED.value,
        ):
            return await self._refuse(db, CANCEL_NOT_PENDING)

        await self._release_hold(db, request, user, now)
        await db.commit()
        return True, ''

    @staticmethod
    def remember_auto_rejected(db: AsyncSession, request_ids: list[int], *, source_transaction_id: int) -> None:
        """Запоминает в сессии заявки, отклонённые сторно, — до commit уведомлять нельзя."""
        if request_ids:
            db.info.setdefault(_AUTO_REJECTED_SESSION_KEY, []).append((list(request_ids), source_transaction_id))

    async def notify_remembered_auto_rejections(self, db: AsyncSession) -> None:
        """После commit: уведомления по заявкам, отклонённым сторно в этой сессии."""
        for request_ids, source_transaction_id in db.info.pop(_AUTO_REJECTED_SESSION_KEY, None) or []:
            await self.notify_auto_rejected(db, request_ids, source_transaction_id=source_transaction_id)

    async def notify_auto_rejected(
        self, db: AsyncSession, request_ids: list[int], *, source_transaction_id: int
    ) -> None:
        """После commit: сообщает пользователю и админам об автоматическом отказе по сторно.

        Уведомляет только о заявках, которые действительно отклонены сторно (после
        отката транзакции заявка осталась бы в ожидании — о ней молчим). Ошибки
        доставки не влияют на деньги: заявка уже отклонена и удержание возвращено.
        """
        if not request_ids or not settings.BOT_TOKEN:
            return
        from app.bot_factory import create_bot
        from app.services.admin_notification_service import AdminNotificationService
        from app.services.notification_delivery_service import notification_delivery_service

        bot = create_bot()
        try:
            for request_id in request_ids:
                try:
                    request = await db.get(WithdrawalRequest, request_id, populate_existing=True)
                    if (
                        request is None
                        or request.status != WithdrawalRequestStatus.REJECTED.value
                        or request.admin_comment != AUTO_REJECT_REVERSAL_COMMENT
                    ):
                        continue
                    user = await db.get(User, request.user_id)
                    if user is None:
                        continue
                    texts = get_texts(user.language)
                    amount = texts.format_price(request.amount_kopeks)
                    message = texts.t(
                        'REFERRAL_WITHDRAWAL_AUTO_REJECTED',
                        '❌ <b>Заявка на вывод #{id} отклонена автоматически</b>\n\n'
                        'Сумма: <b>{amount}</b>\n'
                        'Реферальное начисление сторнировано: платёж приглашённого возвращён или оспорен.',
                    ).format(id=request.id, amount=amount)
                    if request.is_hold_released:
                        message += '\n\n' + texts.t(
                            'REFERRAL_WITHDRAWAL_HOLD_RELEASED', '↩️ Удержанная сумма {amount} возвращена на баланс.'
                        ).format(amount=amount)
                    await notification_delivery_service.notify_withdrawal_rejected(
                        user=user,
                        amount_kopeks=request.amount_kopeks,
                        comment=AUTO_REJECT_REVERSAL_COMMENT,
                        bot=bot,
                        telegram_message=message,
                    )
                    await AdminNotificationService(bot).send_withdrawal_auto_rejected_notification(
                        user, request, source_transaction_id=source_transaction_id
                    )
                except Exception as error:
                    logger.warning(
                        'Не удалось уведомить об автоматическом отказе по заявке на вывод',
                        request_id=request_id,
                        error=str(error),
                    )
        finally:
            await bot.session.close()

    async def complete_request(
        self, db: AsyncSession, request_id: int, admin_id: int, comment: str | None = None
    ) -> tuple[bool, str]:
        """Отмечает заявку как выполненную (деньги переведены)."""
        result = await db.execute(
            select(WithdrawalRequest)
            .where(WithdrawalRequest.id == request_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        request = result.scalar_one_or_none()

        if not request:
            return False, 'Заявка не найдена'

        if request.status != WithdrawalRequestStatus.APPROVED.value:
            return False, 'Заявка не в статусе "одобрена"'

        admin_comment = request.admin_comment
        if comment:
            admin_comment = (admin_comment or '') + f'\n{comment}'

        if not await self._transition(
            db,
            request,
            WithdrawalRequestStatus.APPROVED.value,
            WithdrawalRequestStatus.COMPLETED.value,
            processed_by=admin_id,
            processed_at=datetime.now(UTC),
            admin_comment=admin_comment,
        ):
            return False, 'Заявка не в статусе "одобрена"'

        await db.commit()
        return True, ''

    # ==================== ФОРМАТИРОВАНИЕ ====================

    def format_balance_stats_for_user(self, stats: dict, texts) -> str:
        """Форматирует статистику баланса для пользователя."""
        text = ''
        text += (
            texts.t('REFERRAL_WITHDRAWAL_STATS_EARNED', '📈 Всего заработано с рефералов: <b>{amount}</b>').format(
                amount=texts.format_price(stats['total_earned'])
            )
            + '\n'
        )

        text += (
            texts.t('REFERRAL_WITHDRAWAL_STATS_SPENT', '💳 Потрачено на подписки: <b>{amount}</b>').format(
                amount=texts.format_price(stats['referral_spent'])
            )
            + '\n'
        )

        text += (
            texts.t('REFERRAL_WITHDRAWAL_STATS_WITHDRAWN', '💸 Выведено: <b>{amount}</b>').format(
                amount=texts.format_price(stats['withdrawn'])
            )
            + '\n'
        )

        if stats['pending'] > 0:
            text += (
                texts.t('REFERRAL_WITHDRAWAL_STATS_PENDING', '⏳ На рассмотрении: <b>{amount}</b>').format(
                    amount=texts.format_price(stats['pending'])
                )
                + '\n'
            )

        if stats.get('pending_held', 0) > 0:
            text += (
                texts.t('REFERRAL_WITHDRAWAL_STATS_HELD', '🔒 Удержано под заявку: <b>{amount}</b>').format(
                    amount=texts.format_price(stats['pending_held'])
                )
                + '\n'
            )

        if stats.get('maturing', 0) > 0:
            text += (
                texts.t(
                    'REFERRAL_WITHDRAWAL_STATS_MATURING',
                    '🌱 Созревает: <b>{amount}</b> — станет доступно к выводу через {days} дн. после начисления',
                ).format(amount=texts.format_price(stats['maturing']), days=stats.get('earning_hold_days', 0))
                + '\n'
            )

        text += '\n'
        text += (
            texts.t('REFERRAL_WITHDRAWAL_STATS_AVAILABLE', '✅ <b>Доступно к выводу: {amount}</b>').format(
                amount=texts.format_price(stats['available_total'])
            )
            + '\n'
        )

        if stats['only_referral_mode']:
            text += (
                texts.t('REFERRAL_WITHDRAWAL_ONLY_REF_MODE', '<i>ℹ️ Выводить можно только реферальный баланс</i>') + '\n'
            )

        return text

    def format_analysis_for_admin(self, analysis: dict, language: str = 'ru') -> str:
        """Форматирует анализ для отображения админу."""
        risk_emoji = {'low': '🟢', 'medium': '🟡', 'high': '🟠', 'critical': '🔴'}

        text = (
            get_texts(language)
            .t(
                'ADMIN_WITHDRAWAL_UI_000',
                '\n🔍 <b>Анализ на подозрительную активность</b>\n\n{v0} Уровень риска: <b>{v1}</b>\n📊 Оценка риска: <b>{v2}/100</b>\n{v3}\n',
            )
            .format(
                v0=risk_emoji.get(analysis['risk_level'], '⚪'),
                v1=localize_withdrawal_detail(analysis['risk_level'].upper(), language),
                v2=analysis['risk_score'],
                v3=localize_withdrawal_detail(analysis.get('recommendation_text', ''), language),
            )
        )

        if analysis.get('flags'):
            text += get_texts(language).t('ADMIN_WITHDRAWAL_UI_001', '\n⚠️ <b>Предупреждения:</b>\n')
            for flag in analysis['flags']:
                text += f'  {localize_withdrawal_detail(flag, language)}\n'

        details = analysis.get('details', {})

        # Статистика баланса
        if 'balance_stats' in details:
            bs = details['balance_stats']
            text += get_texts(language).t('ADMIN_WITHDRAWAL_UI_002', '\n💰 <b>Баланс:</b>\n')
            text += (
                get_texts(language)
                .t('ADMIN_WITHDRAWAL_UI_003', '• Заработано с рефералов: {v0:.0f}₽\n')
                .format(v0=bs['total_earned'] / 100)
            )
            text += (
                get_texts(language)
                .t('ADMIN_WITHDRAWAL_UI_004', '• Собственные пополнения: {v0:.0f}₽\n')
                .format(v0=bs['own_deposits'] / 100)
            )
            text += (
                get_texts(language)
                .t('ADMIN_WITHDRAWAL_UI_005', '• Потрачено: {v0:.0f}₽\n')
                .format(v0=bs['spending'] / 100)
            )
            text += (
                get_texts(language)
                .t('ADMIN_WITHDRAWAL_UI_006', '• Уже выведено: {v0:.0f}₽\n')
                .format(v0=bs['withdrawn'] / 100)
            )

        # Статистика по рефералам
        if 'referral_deposits' in details:
            rd = details['referral_deposits']
            text += get_texts(language).t('ADMIN_WITHDRAWAL_UI_007', '\n👥 <b>Рефералы:</b>\n')
            text += (
                get_texts(language)
                .t('ADMIN_WITHDRAWAL_UI_008', '• Всего: {v0}\n')
                .format(v0=details.get('referral_count', 0))
            )
            text += (
                get_texts(language).t('ADMIN_WITHDRAWAL_UI_009', '• Платящих: {v0}\n').format(v0=rd['paying_referrals'])
            )
            text += (
                get_texts(language)
                .t('ADMIN_WITHDRAWAL_UI_010', '• Всего пополнений: {v0} ({v1:.0f}₽)\n')
                .format(v0=rd['total_deposits'], v1=rd['total_amount'] / 100)
            )

        # Подозрительные рефералы
        if details.get('suspicious_referrals'):
            text += get_texts(language).t('ADMIN_WITHDRAWAL_UI_011', '\n🚨 <b>Подозрительные рефералы:</b>\n')
            for sr in details['suspicious_referrals'][:5]:
                text += (
                    get_texts(language)
                    .t('ADMIN_WITHDRAWAL_UI_013', '• {v0}: {v1} поп., {v2:.0f}₽\n')
                    .format(v0=html.escape(sr['name']), v1=sr['deposits_count'], v2=sr['deposits_total'] / 100)
                )
                text += (
                    get_texts(language)
                    .t('ADMIN_WITHDRAWAL_UI_014', '  Флаги: {v0}\n')
                    .format(v0=', '.join(localize_withdrawal_detail(flag, language) for flag in sr['flags']))
                )

        # Источники дохода
        if 'earnings_by_reason' in details:
            text += get_texts(language).t('ADMIN_WITHDRAWAL_UI_012', '\n📊 <b>Источники дохода:</b>\n')
            reason_names = {
                'referral_first_topup': get_texts(language).t('ADMIN_WITHDRAWAL_UI_015', 'Бонус за 1-е пополнение'),
                'referral_commission_topup': get_texts(language).t('ADMIN_WITHDRAWAL_UI_016', 'Комиссия с пополнений'),
                'referral_commission': get_texts(language).t('ADMIN_WITHDRAWAL_UI_017', 'Комиссия с покупок'),
            }
            for reason, data in details['earnings_by_reason'].items():
                name = reason_names.get(reason, reason)
                text += (
                    get_texts(language)
                    .t('ADMIN_WITHDRAWAL_UI_018', '• {v0}: {v1} шт. ({v2:.0f}₽)\n')
                    .format(v0=name, v1=data['count'], v2=data['total'] / 100)
                )

        return text


# Синглтон сервиса
referral_withdrawal_service = ReferralWithdrawalService()
