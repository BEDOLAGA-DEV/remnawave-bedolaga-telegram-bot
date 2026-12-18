"""Service for atomic contest attempt operations.

The outcome of a round is decided here, from the round payload stored on the
server. Both the bot and the cabinet go through this service, so the answer
check, the ``max_winners`` limit and the prize are the same on every surface.

Locks are taken in the order round -> user -> subscription. The attempt, the
winner slot and the prize are written in one transaction with one commit;
events and the Lava schedule shift run only after that commit.
"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime

import structlog
from sqlalchemy import and_, case, select
from sqlalchemy.exc import DBAPIError, IntegrityError, InterfaceError, OperationalError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.config import settings
from app.database.constants import ALIVE_SUBSCRIPTION_STATUSES
from app.database.crud.contest import create_attempt, get_attempt, update_attempt
from app.database.crud.subscription import extend_subscription
from app.database.crud.transaction import create_transaction, emit_transaction_side_effects
from app.database.crud.user import add_user_balance, get_user_by_id
from app.database.models import (
    ContestAttempt,
    ContestRound,
    ContestTemplate,
    Subscription,
    SubscriptionStatus,
    TransactionType,
    User,
)
from app.services.contests.enums import PrizeType, RoundStatus
from app.services.contests.games import get_game_strategy


logger = structlog.get_logger(__name__)


# Why a won prize was not credited. The attempt still counts as a win.
PRIZE_ERROR_NO_SUBSCRIPTION = 'no_subscription'
PRIZE_ERROR_NO_USER = 'no_user'
PRIZE_ERROR_INVALID_VALUE = 'invalid_value'
PRIZE_ERROR_UNSUPPORTED = 'unsupported'
# Every subscription that could take the days has a live recurring payment.
PRIZE_ERROR_AUTOPAY_BLOCKED = 'autopay_blocked'
# Writing the prize failed with an error that is not transient.
PRIZE_ERROR_FAILED = 'failed'

MAX_PRIZE_DAYS = 3650
MAX_PRIZE_KOPEKS = 2**31 - 1
MAX_CUSTOM_PRIZE_LENGTH = ContestTemplate.__table__.c.prize_value.type.length

# serialization failure, deadlock, lock timeout, statement timeout
_TRANSIENT_SQLSTATES = frozenset({'40001', '40P01', '55P03', '57014'})

_PRIZE_TYPES = frozenset({PrizeType.DAYS.value, PrizeType.BALANCE.value, PrizeType.CUSTOM.value})


def parse_prize_value(prize_type: str, prize_value: str | None) -> int | str | None:
    """The usable prize amount: days or kopeks as ``int``, custom text as ``str``.

    ``balance`` is in kopeks (``'50000'`` is 500 ₽). An empty ``days`` value is
    one day, the template default. ``None`` when the value cannot be credited:
    not a plain ASCII number, out of range, empty for ``balance`` or ``custom``.
    """
    value = (prize_value or '').strip()
    if prize_type == PrizeType.DAYS.value and not value:
        return 1
    if prize_type == PrizeType.CUSTOM.value:
        return value if value and len(value) <= MAX_CUSTOM_PRIZE_LENGTH else None
    if prize_type not in (PrizeType.DAYS.value, PrizeType.BALANCE.value):
        return None
    if not (value.isascii() and value.isdigit()):
        return None
    try:
        number = int(value)
    except ValueError:
        return None
    upper = MAX_PRIZE_DAYS if prize_type == PrizeType.DAYS.value else MAX_PRIZE_KOPEKS
    return number if 1 <= number <= upper else None


def is_valid_prize_type(prize_type: str) -> bool:
    return prize_type in _PRIZE_TYPES


def is_transient_db_error(error: BaseException) -> bool:
    """A failure that may pass on retry: lost connection, timeout, deadlock."""
    if isinstance(error, (OperationalError, InterfaceError, ConnectionError, TimeoutError)):
        return True
    if isinstance(error, DBAPIError):
        if error.connection_invalidated:
            return True
        return getattr(error.orig, 'sqlstate', None) in _TRANSIENT_SQLSTATES
    return False


@dataclass
class PrizeAward:
    """What the winner received."""

    prize_type: str
    days: int = 0
    kopeks: int = 0
    custom_text: str = ''
    message: str = ''
    error: str | None = None


@dataclass
class AttemptResult:
    """Result of processing a contest attempt."""

    success: bool
    is_winner: bool
    message: str
    already_played: bool = False
    round_finished: bool = False
    disabled: bool = False
    unsupported: bool = False
    answer_correct: bool = False
    prize: PrizeAward | None = None
    # Nothing was saved because of a transient failure; the same answer can be sent again.
    retryable: bool = False


class _PrizeNotApplied(Exception):
    """``add_user_balance`` failed; it only fails on its locking read, so the cause is transient."""


AfterCommit = Callable[[], Awaitable[None]]


class ContestAttemptService:
    """Service for processing contest attempts with atomic operations."""

    async def submit_answer(
        self,
        db: AsyncSession,
        round_id: int,
        user_id: int,
        answer: str,
        language: str,
    ) -> AttemptResult:
        """Check an answer and record the attempt in one request.

        Used by bot button games and by the cabinet for every game type.

        Args:
            db: Database session
            round_id: Round ID
            user_id: User ID
            answer: Answer in the strategy format (``quest_<idx>``, flag, text...)
            language: User's language

        Returns:
            AttemptResult with outcome details
        """
        return await self._process(
            db,
            round_id=round_id,
            user_id=user_id,
            answer=answer,
            stored_answer=str(answer),
            language=language,
            pending=False,
        )

    async def process_text_attempt(
        self,
        db: AsyncSession,
        round_obj: ContestRound,
        user_id: int,
        text_answer: str,
        language: str,
    ) -> AttemptResult:
        """Answer a bot text game whose pending attempt was created at render.

        Args:
            db: Database session
            round_obj: Contest round
            user_id: User ID
            text_answer: User's text answer
            language: User's language

        Returns:
            AttemptResult with outcome details
        """
        return await self._process(
            db,
            round_id=round_obj.id,
            user_id=user_id,
            answer=text_answer,
            stored_answer=text_answer.strip().upper(),
            language=language,
            pending=True,
        )

    async def create_pending_attempt(
        self,
        db: AsyncSession,
        round_id: int,
        user_id: int,
    ) -> ContestAttempt | None:
        """
        Create a pending attempt for text-input games.
        This blocks re-entry while user is answering.

        Args:
            db: Database session
            round_id: Round ID
            user_id: User ID

        Returns:
            Created attempt or None if already exists
        """
        existing = await get_attempt(db, round_id, user_id)
        if existing:
            return None

        return await create_attempt(
            db,
            round_id=round_id,
            user_id=user_id,
            answer=None,
            is_winner=False,
        )

    async def _process(
        self,
        db: AsyncSession,
        *,
        round_id: int,
        user_id: int,
        answer: str,
        stored_answer: str,
        language: str,
        pending: bool,
        grant_prize: bool = True,
    ) -> AttemptResult:
        """Lock the round, check the answer, write the attempt and the prize, commit once."""
        texts = self._texts(language)
        prize_type = prize_value = None
        prize_stage = False
        try:
            round_obj, template = await self._lock_round(db, round_id)
            rejection = self._reject_closed_round(round_obj, template, texts)
            if rejection is not None:
                await db.rollback()
                return rejection
            prize_type, prize_value = template.prize_type, template.prize_value

            strategy = get_game_strategy(template.slug)
            if not strategy:
                await db.rollback()
                return self._failure(texts.t('CONTEST_UNKNOWN', 'Тип конкурса не поддерживается.'), unsupported=True)

            attempt = await self._find_attempt(db, round_id, user_id)
            if pending and attempt is None:
                await db.rollback()
                return self._failure(texts.t('CONTEST_NOT_STARTED', 'Сначала начните игру.'))
            if (attempt is not None and not pending) or (pending and attempt.answer is not None):
                await db.rollback()
                return self._already_played(texts)

            check_result = strategy.check_answer(answer, round_obj.payload or {}, language)
            answer_correct = bool(check_result.is_correct)
            is_winner = await self._atomic_winner_check(db, round_id, answer_correct)
            if is_winner:
                await self._lock_winner(db, user_id)

            if pending:
                await update_attempt(db, attempt, answer=stored_answer, is_winner=is_winner, commit=False)
            else:
                try:
                    await create_attempt(
                        db,
                        round_id=round_id,
                        user_id=user_id,
                        answer=stored_answer,
                        is_winner=is_winner,
                        commit=False,
                    )
                except IntegrityError:
                    # The same user's attempt was created outside this lock (bot text game render).
                    await db.rollback()
                    return self._already_played(texts)

            prize: PrizeAward | None = None
            after_commit: AfterCommit | None = None
            if is_winner:
                prize_stage = True
                if grant_prize:
                    prize, after_commit = await self._award_prize(db, user_id, template, texts)
                else:
                    prize = self._not_credited(texts, prize_type, PRIZE_ERROR_FAILED)
            await db.commit()
        except Exception as error:
            await self._rollback_quietly(db)
            if isinstance(error, _PrizeNotApplied) or is_transient_db_error(error):
                logger.warning(
                    'Contest attempt not saved after a transient failure',
                    user_id=user_id,
                    round_id=round_id,
                    error=str(error),
                )
                return self._failure(
                    texts.t('ERROR_TRY_AGAIN', '❌ Произошла ошибка. Попробуйте еще раз.'),
                    retryable=True,
                )
            if prize_stage and grant_prize:
                logger.error(
                    'Contest prize could not be written, recording the win without it',
                    user_id=user_id,
                    round_id=round_id,
                    prize_type=prize_type,
                    prize_value=prize_value,
                    error=str(error),
                )
                return await self._process(
                    db,
                    round_id=round_id,
                    user_id=user_id,
                    answer=answer,
                    stored_answer=stored_answer,
                    language=language,
                    pending=pending,
                    grant_prize=False,
                )
            raise

        # Committed: from here on nothing may report the attempt as unsaved.
        if after_commit is not None:
            try:
                await after_commit()
            except Exception as error:
                logger.warning(
                    'Contest prize follow-up failed after commit',
                    user_id=user_id,
                    round_id=round_id,
                    error=str(error),
                )
        if prize is not None and prize.error:
            logger.warning(
                'Contest prize not credited',
                user_id=user_id,
                round_id=round_id,
                prize_type=prize_type,
                prize_value=prize_value,
                reason=prize.error,
            )
        logger.info(
            'Contest attempt processed',
            user_id=user_id,
            round_obj_id=round_id,
            answer=stored_answer,
            is_winner=is_winner,
        )

        if is_winner:
            win_text = texts.t('CONTEST_WIN', '🎉 Победа! ').strip()
            return AttemptResult(
                success=True,
                is_winner=True,
                message=f'{win_text} {prize.message}'.strip(),
                answer_correct=True,
                prize=prize,
            )
        if answer_correct:
            lose_text = texts.t(
                'CONTEST_ROUND_FULL',
                'Все призы раунда уже разобраны — попробуйте в следующем раунде.',
            )
        else:
            lose_text = check_result.response_text or texts.t(
                'CONTEST_LOSE', 'Не верно, попробуй снова в следующем раунде.'
            )
        return AttemptResult(success=True, is_winner=False, message=lose_text, answer_correct=answer_correct)

    async def _lock_round(
        self,
        db: AsyncSession,
        round_id: int,
    ) -> tuple[ContestRound | None, ContestTemplate | None]:
        """Lock the round row and load fresh round and template state."""
        result = await db.execute(
            select(ContestRound)
            .where(ContestRound.id == round_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        round_obj = result.scalar_one_or_none()
        if round_obj is None:
            return None, None
        template_result = await db.execute(
            select(ContestTemplate)
            .where(ContestTemplate.id == round_obj.template_id)
            .execution_options(populate_existing=True)
        )
        return round_obj, template_result.scalar_one_or_none()

    async def _lock_winner(self, db: AsyncSession, user_id: int) -> None:
        """Lock the winner's user row before the attempt row is written.

        Two parallel wins of one user queue here instead of deadlocking on the
        attempt's foreign key. ``FOR NO KEY UPDATE``, as in ``lock_user_for_pricing``:
        a recurring payment that holds the subscription can still insert its
        ``Transaction`` (key share on the user) and release the subscription.
        """
        await db.execute(select(User.id).where(User.id == user_id).with_for_update(key_share=True))

    async def _find_attempt(self, db: AsyncSession, round_id: int, user_id: int) -> ContestAttempt | None:
        """Read the user's attempt as committed now, not as cached in the session."""
        result = await db.execute(
            select(ContestAttempt)
            .where(and_(ContestAttempt.round_id == round_id, ContestAttempt.user_id == user_id))
            .execution_options(populate_existing=True)
        )
        return result.scalar_one_or_none()

    def _reject_closed_round(
        self,
        round_obj: ContestRound | None,
        template: ContestTemplate | None,
        texts,
    ) -> AttemptResult | None:
        now = datetime.now(UTC)
        if (
            round_obj is None
            or round_obj.status != RoundStatus.ACTIVE.value
            or round_obj.starts_at > now
            or round_obj.ends_at < now
        ):
            return self._failure(
                texts.t('CONTEST_ROUND_FINISHED', 'Раунд завершён или недоступен.'),
                round_finished=True,
            )
        if template is None or not template.is_enabled:
            return self._failure(texts.t('CONTEST_DISABLED', 'Игра отключена.'), disabled=True)
        return None

    @staticmethod
    def _failure(message: str, **flags: bool) -> AttemptResult:
        return AttemptResult(success=False, is_winner=False, message=message, **flags)

    def _already_played(self, texts) -> AttemptResult:
        return self._failure(
            texts.t('CONTEST_ALREADY_PLAYED', 'У вас уже была попытка в этом раунде.'),
            already_played=True,
        )

    @staticmethod
    async def _rollback_quietly(db: AsyncSession) -> None:
        try:
            await db.rollback()
        except Exception as error:
            logger.warning('Contest attempt rollback failed', error=str(error))

    async def _atomic_winner_check(
        self,
        db: AsyncSession,
        round_id: int,
        is_winner: bool,
    ) -> bool:
        """
        Atomically check and take a winner slot.
        Uses SELECT FOR UPDATE to prevent race conditions. The increment is
        flushed, not committed: the caller commits it with the attempt, so a
        rejected attempt never takes a slot.

        Args:
            db: Database session
            round_id: Round ID
            is_winner: Whether user answered correctly

        Returns:
            True if user is a winner, False if max winners reached
        """
        if not is_winner:
            return False

        stmt = (
            select(ContestRound)
            .where(ContestRound.id == round_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        result = await db.execute(stmt)
        round_obj = result.scalar_one()

        if round_obj.winners_count >= round_obj.max_winners:
            return False

        round_obj.winners_count += 1
        await db.flush()
        return True

    def _not_credited(self, texts, prize_type: str | None, error: str) -> PrizeAward:
        if error == PRIZE_ERROR_AUTOPAY_BLOCKED:
            message = texts.t(
                'CONTEST_PRIZE_AUTOPAY_BLOCKED',
                'Приз не начислен: на подписке включён автоплатёж. Напишите в поддержку.',
            )
        else:
            message = texts.t('CONTEST_PRIZE_NOT_CREDITED', 'Приз не начислен. Напишите в поддержку.')
        return PrizeAward(prize_type=prize_type or '', message=message, error=error)

    async def _award_prize(
        self,
        db: AsyncSession,
        user_id: int,
        template: ContestTemplate,
        texts,
    ) -> tuple[PrizeAward, AfterCommit | None]:
        """
        Write the prize into the caller's transaction, without committing.

        Balance goes through ``add_user_balance`` plus a ``Transaction``, days
        through ``extend_subscription``. Returns what was awarded and the
        follow-up to run after the caller's commit (events, Lava schedule).

        Args:
            db: Database session
            user_id: Winner user ID
            template: Contest template with prize info
            texts: Localized texts of the user

        Returns:
            What was awarded, and the post-commit follow-up if any
        """
        prize_type = template.prize_type or PrizeType.DAYS.value
        template_name = template.name

        if not is_valid_prize_type(prize_type):
            return self._not_credited(texts, prize_type, PRIZE_ERROR_UNSUPPORTED), None
        value = parse_prize_value(prize_type, template.prize_value)
        if value is None:
            return self._not_credited(texts, prize_type, PRIZE_ERROR_INVALID_VALUE), None

        if prize_type == PrizeType.CUSTOM.value:
            return PrizeAward(prize_type=prize_type, custom_text=value, message=f'🎁 {value}'), None

        if prize_type == PrizeType.DAYS.value:
            subscription, error = await self._lock_prize_subscription(db, user_id)
            if subscription is None:
                return self._not_credited(texts, prize_type, error or PRIZE_ERROR_NO_SUBSCRIPTION), None
            tariff_name = subscription.tariff.name if subscription.tariff else None
            subscription_id = subscription.id
            await extend_subscription(db, subscription, value, commit=False)
            prize_text = texts.t('CONTEST_PRIZE_GRANTED', 'Бонус {days} дней зачислен!').format(days=value)
            if tariff_name:
                suffix = texts.t('CONTEST_PRIZE_SUBSCRIPTION_SUFFIX', '(подписка «{tariff}»)').format(
                    tariff=tariff_name
                )
                prize_text = f'{prize_text} {suffix}'

            async def shift_lava_schedule() -> None:
                from app.services.payment.lava import shift_lava_next_charge_after_manual_extension

                await shift_lava_next_charge_after_manual_extension(db, subscription_id, value)

            return PrizeAward(prize_type=prize_type, days=value, message=prize_text), shift_lava_schedule

        user = await get_user_by_id(db, user_id)
        if not user:
            return self._not_credited(texts, prize_type, PRIZE_ERROR_NO_USER), None
        description = f'Приз конкурса «{template_name}»'
        credited = await add_user_balance(
            db,
            user,
            value,
            description=description,
            create_transaction=False,
            commit=False,
        )
        if not credited:
            raise _PrizeNotApplied('balance credit failed')
        transaction = await create_transaction(
            db,
            user_id=user_id,
            type=TransactionType.DEPOSIT,
            amount_kopeks=value,
            description=description,
            commit=False,
        )

        async def emit_side_effects() -> None:
            await emit_transaction_side_effects(
                db,
                transaction,
                amount_kopeks=value,
                user_id=user_id,
                type=TransactionType.DEPOSIT,
                description=description,
            )

        message = texts.t('CONTEST_BALANCE_GRANTED', 'Бонус {amount} зачислен!').format(
            amount=settings.format_price(value)
        )
        return PrizeAward(prize_type=prize_type, kopeks=value, message=message), emit_side_effects

    async def _lock_prize_subscription(
        self,
        db: AsyncSession,
        user_id: int,
    ) -> tuple[Subscription | None, str]:
        """Pick and lock the subscription for bonus days, reading it fresh under the user lock.

        Same choice as before: not daily first, then most days left, and only a
        subscription that ``extend_subscription`` accepts (no live HOT Pay or
        CisPay billing). The status is checked again on the row read under the
        lock: a subscription disabled or deleted meanwhile is skipped, and the
        choice is made once more from what is left. Nothing here commits.
        """
        from app.services.cispay_recurrent_guard import has_live_cispay
        from app.services.payhot_recurrent_guard import has_live_payhot

        tried: set[int] = set()
        autopay_blocked = False
        for _ in range(2):
            candidates = [c for c in await self._prize_subscriptions(db, user_id) if c not in tried]
            if not candidates:
                break
            for candidate_id in candidates:
                tried.add(candidate_id)
                await db.execute(select(Subscription.id).where(Subscription.id == candidate_id).with_for_update())
                subscription = await db.scalar(
                    select(Subscription)
                    .options(selectinload(Subscription.tariff))
                    .where(Subscription.id == candidate_id, Subscription.user_id == user_id)
                    .execution_options(populate_existing=True)
                )
                if subscription is None or not self._can_take_bonus_days(subscription):
                    continue
                if await has_live_payhot(db, candidate_id) or await has_live_cispay(db, candidate_id):
                    autopay_blocked = True
                    continue
                return subscription, None
        return None, PRIZE_ERROR_AUTOPAY_BLOCKED if autopay_blocked else PRIZE_ERROR_NO_SUBSCRIPTION

    @staticmethod
    def _can_take_bonus_days(subscription: Subscription) -> bool:
        """A disabled subscription stays disabled; an expired one may be revived, as before."""
        if settings.is_multi_tariff_enabled():
            return subscription.status in ALIVE_SUBSCRIPTION_STATUSES
        return subscription.status != SubscriptionStatus.DISABLED.value

    async def _prize_subscriptions(self, db: AsyncSession, user_id: int) -> list[int]:
        """IDs of subscriptions that can take bonus days, best first."""
        query = (
            select(Subscription)
            .options(selectinload(Subscription.tariff))
            .where(Subscription.user_id == user_id)
            .execution_options(populate_existing=True)
        )
        if not settings.is_multi_tariff_enabled():
            # Same pick as get_subscription_by_user_id, without its status update (it commits)
            # and without a disabled subscription: a prize must not lift a disable.
            subscription = await db.scalar(
                query.where(Subscription.status != SubscriptionStatus.DISABLED.value)
                .order_by(
                    case(
                        (Subscription.status == SubscriptionStatus.ACTIVE.value, 0),
                        (Subscription.status == SubscriptionStatus.TRIAL.value, 1),
                        else_=2,
                    ),
                    Subscription.end_date.desc().nulls_last(),
                    Subscription.created_at.desc(),
                )
                .limit(1)
            )
            return [subscription.id] if subscription else []

        subscriptions = (
            await db.scalars(
                query.where(Subscription.status.in_(tuple(ALIVE_SUBSCRIPTION_STATUSES))).order_by(
                    Subscription.created_at.desc()
                )
            )
        ).all()
        ordered = sorted(
            subscriptions,
            key=lambda s: (bool(s.tariff and getattr(s.tariff, 'is_daily', False)), -s.days_left),
        )
        return [subscription.id for subscription in ordered]

    @staticmethod
    def _texts(language: str):
        from app.localization.texts import get_texts

        return get_texts(language)


# Singleton instance
contest_attempt_service = ContestAttemptService()
