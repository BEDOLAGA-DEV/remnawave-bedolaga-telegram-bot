"""Cabinet contests: the server decides the outcome of a round.

``POST /cabinet/contests/{round_id}/answer`` checks the answer against the
round payload through the same strategies and the same ``ContestAttemptService``
as the bot: the ``max_winners`` limit, one attempt per user and a balance
prize recorded as a ``Transaction``. ``GET /cabinet/contests/{round_id}``
returns nothing that depends on the correct answer.

The attempt, the winner slot and the prize share one commit; events and the
Lava schedule shift run after it. Bonus days go to a subscription without a
live recurring payment. When the prize cannot be credited (no subscription,
unusable prize value, autopay, unexpected error) the win still counts and the
user is told to contact support. Only a transient failure before the commit
saves nothing and asks to send the same answer again.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.exc import OperationalError
from structlog.testing import capture_logs

from app.cabinet.routes import contests as contests_routes
from app.config import Settings
from app.database.models import (
    CisPaySubscription,
    ContestAttempt,
    ContestRound,
    ContestTemplate,
    GraceAccessSessionModel,
    PayHotAgreement,
    PayHotChargeAttempt,
    PromoGroup,
    Subscription,
    SubscriptionStatus,
    Tariff,
    TrafficPurchase,
    Transaction,
    User,
    UserPromoGroup,
    tariff_promo_groups,
)
from app.handlers import contests as contest_handlers
from app.services.contest_rotation_service import (
    GAME_ANAGRAM,
    GAME_BLITZ,
    GAME_CIPHER,
    GAME_EMOJI,
    GAME_LOCKS,
    GAME_QUEST,
    GAME_SERVER,
)
from app.services.contests import attempt_service as attempt_module
from app.services.contests.attempt_service import contest_attempt_service
from tests.fixtures.sqlite_memory import memory_session


TABLES = [
    User.__table__,
    Tariff.__table__,
    Subscription.__table__,
    PromoGroup.__table__,
    UserPromoGroup.__table__,
    Transaction.__table__,
    ContestTemplate.__table__,
    ContestRound.__table__,
    ContestAttempt.__table__,
    PayHotAgreement.__table__,
    PayHotChargeAttempt.__table__,
    tariff_promo_groups,
    GraceAccessSessionModel.__table__,
    TrafficPurchase.__table__,
]

ROUND_ID = 101
FLAGS = ['🇸🇪', '🇸🇬', '🇺🇸', '🇩🇪']

PAYLOADS: dict[str, dict] = {
    GAME_QUEST: {'rows': 3, 'cols': 3, 'secret_idx': 7},
    GAME_LOCKS: {'total': 20, 'secret_idx': 7},
    GAME_SERVER: {'flags': FLAGS, 'secret_idx': 2},
    GAME_BLITZ: {'timeout_seconds': 10},
    GAME_CIPHER: {'question': '22-16-14', 'answer': 'VPN'},
    GAME_EMOJI: {'question': '🔐 📡 🌐', 'answer': 'VPN'},
    GAME_ANAGRAM: {'letters': 'PNV', 'answer': 'VPN'},
}

# The same rounds with a different correct answer.
OTHER_SECRET_PAYLOADS: dict[str, dict] = {
    GAME_QUEST: {'rows': 3, 'cols': 3, 'secret_idx': 2},
    GAME_LOCKS: {'total': 20, 'secret_idx': 13},
    GAME_SERVER: {'flags': FLAGS, 'secret_idx': 0},
    GAME_BLITZ: {'timeout_seconds': 10},
    GAME_CIPHER: {'question': '22-16-14', 'answer': 'XRAY'},
    GAME_EMOJI: {'question': '🔐 📡 🌐', 'answer': 'PROXY'},
    GAME_ANAGRAM: {'letters': 'PNV', 'answer': 'NVP'},
}


@pytest.fixture(autouse=True)
def _eligible_and_quiet(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        contests_routes,
        '_resolve_subscription_for_prize',
        AsyncMock(return_value=SimpleNamespace(status=SubscriptionStatus.TRIAL.value)),
    )
    # Side effects after the balance commit are not under test here.
    monkeypatch.setattr('app.services.event_emitter.event_emitter.emit', AsyncMock())
    monkeypatch.setattr(
        'app.services.promo_group_assignment.maybe_assign_promo_group_by_total_spent',
        AsyncMock(),
    )


async def _seed(
    db,
    *,
    slug: str,
    payload: dict | None = None,
    max_winners: int = 1,
    winners_count: int = 0,
    prize_type: str = 'balance',
    prize_value: str = '500',
    is_enabled: bool = True,
    users: int = 1,
) -> list[User]:
    now = datetime.now(UTC)
    people = [
        User(
            id=index,
            telegram_id=1000 + index,
            first_name=f'U{index}',
            language='ru',
            status='active',
            balance_kopeks=0,
        )
        for index in range(1, users + 1)
    ]
    db.add_all(people)
    db.add(
        ContestTemplate(
            id=1,
            slug=slug,
            name='Game',
            prize_type=prize_type,
            prize_value=prize_value,
            max_winners=max_winners,
            is_enabled=is_enabled,
            payload={},
        )
    )
    db.add(
        ContestRound(
            id=ROUND_ID,
            template_id=1,
            starts_at=now - timedelta(hours=1),
            ends_at=now + timedelta(hours=1),
            status='active',
            payload=PAYLOADS[slug] if payload is None else payload,
            max_winners=max_winners,
            winners_count=winners_count,
        )
    )
    await db.commit()
    return people


async def _answer(db, user: User, answer: str):
    return await contests_routes.submit_contest_answer(
        round_id=ROUND_ID,
        request=contests_routes.ContestAnswerRequest(round_id=ROUND_ID, answer=answer),
        user=user,
        db=db,
    )


async def _attempts(db) -> list[ContestAttempt]:
    return list((await db.scalars(select(ContestAttempt).order_by(ContestAttempt.id))).all())


async def _transactions(db) -> list[Transaction]:
    return list((await db.scalars(select(Transaction))).all())


async def _winners_count(db) -> int:
    return await db.scalar(select(ContestRound.winners_count).where(ContestRound.id == ROUND_ID))


@pytest.mark.parametrize(('slug', 'prefix'), [(GAME_LOCKS, 'locks'), (GAME_QUEST, 'quest')])
@pytest.mark.parametrize('winners_count', [0, 1])
async def test_self_declared_secret_does_not_win(monkeypatch, slug: str, prefix: str, winners_count: int) -> None:
    async with memory_session(monkeypatch, TABLES) as db:
        (user,) = await _seed(db, slug=slug, winners_count=winners_count)

        result = await _answer(db, user, '3_3')

        assert result.is_winner is False, "'3_3' must lose: the round secret is 7"
        assert [(a.answer, a.is_winner) for a in await _attempts(db)] == [(f'{prefix}_3', False)]
        assert await _transactions(db) == []
        assert await _winners_count(db) == winners_count


@pytest.mark.parametrize(('slug', 'prefix'), [(GAME_LOCKS, 'locks'), (GAME_QUEST, 'quest')])
@pytest.mark.parametrize('answer', ['7', ' 7 ', '7_3', '7_undefined'])
async def test_index_answer_wins_in_new_and_legacy_format(monkeypatch, slug: str, prefix: str, answer: str) -> None:
    async with memory_session(monkeypatch, TABLES) as db:
        (user,) = await _seed(db, slug=slug)

        result = await _answer(db, user, answer)

        assert result.is_winner is True
        assert result.message == '🎉 Congratulations! You won! Balance increased by 5'
        assert (result.prize_type, result.prize_value) == ('balance', '500')
        assert [(a.answer, a.is_winner) for a in await _attempts(db)] == [(f'{prefix}_7', True)]
        assert await _winners_count(db) == 1


@pytest.mark.parametrize('answer', ['', 'abc', '-1', 'quest_7', '²', '_7'])
async def test_malformed_index_answer_is_rejected_without_attempt(monkeypatch, answer: str) -> None:
    async with memory_session(monkeypatch, TABLES) as db:
        (user,) = await _seed(db, slug=GAME_QUEST)

        with pytest.raises(HTTPException) as error:
            await _answer(db, user, answer)

        assert error.value.status_code == 400
        assert await _attempts(db) == []


async def test_exhausted_max_winners_gives_no_win(monkeypatch) -> None:
    async with memory_session(monkeypatch, TABLES) as db:
        (user,) = await _seed(db, slug=GAME_LOCKS, max_winners=1, winners_count=1)

        result = await _answer(db, user, '7')

        assert result.is_winner is False
        assert result.message == 'Try again next round'
        assert result.prize_type is None
        assert [(a.answer, a.is_winner) for a in await _attempts(db)] == [('locks_7', False)]
        assert await _transactions(db) == []
        assert await _winners_count(db) == 1
        await db.refresh(user)
        assert user.balance_kopeks == 0


async def test_blitz_wins_only_within_max_winners(monkeypatch) -> None:
    async with memory_session(monkeypatch, TABLES) as db:
        first, second = await _seed(db, slug=GAME_BLITZ, max_winners=1, users=2)

        first_result = await _answer(db, first, 'blitz')
        second_result = await _answer(db, second, 'Blitz')

        assert first_result.is_winner is True
        assert second_result.is_winner is False
        assert await _winners_count(db) == 1
        assert [t.user_id for t in await _transactions(db)] == [first.id]


async def test_disabled_template_is_rejected(monkeypatch) -> None:
    async with memory_session(monkeypatch, TABLES) as db:
        (user,) = await _seed(db, slug=GAME_LOCKS, is_enabled=False)

        with pytest.raises(HTTPException) as error:
            await _answer(db, user, '7')

        assert error.value.status_code == 400
        assert await _attempts(db) == []

        # The bot goes through the same service and is rejected as well.
        result = await contest_attempt_service.submit_answer(
            db, round_id=ROUND_ID, user_id=user.id, answer='locks_7', language='ru'
        )
        assert result.disabled is True
        assert result.is_winner is False
        assert await _attempts(db) == []
        assert await _winners_count(db) == 0


async def test_balance_prize_writes_transaction(monkeypatch) -> None:
    async with memory_session(monkeypatch, TABLES) as db:
        (user,) = await _seed(db, slug=GAME_CIPHER, prize_type='balance', prize_value='1550')

        result = await _answer(db, user, ' vpn ')

        assert result.is_winner is True
        assert result.message == '🎉 Congratulations! You won! Balance increased by 15.50'
        transactions = await _transactions(db)
        assert [(t.user_id, t.type, t.amount_kopeks, t.payment_method) for t in transactions] == [
            (user.id, 'deposit', 1550, None)
        ]
        await db.refresh(user)
        assert user.balance_kopeks == 1550


async def test_bot_answer_path_writes_transaction(monkeypatch) -> None:
    async with memory_session(monkeypatch, TABLES) as db:
        (user,) = await _seed(db, slug=GAME_BLITZ, prize_type='balance', prize_value='300')

        result = await contest_attempt_service.submit_answer(
            db, round_id=ROUND_ID, user_id=user.id, answer='blitz', language='ru'
        )

        assert result.is_winner is True
        assert result.message.startswith('🎉 Победа!')
        assert [(t.type, t.amount_kopeks) for t in await _transactions(db)] == [('deposit', 300)]
        await db.refresh(user)
        assert user.balance_kopeks == 300


async def test_bot_text_answer_path_writes_transaction_once(monkeypatch) -> None:
    async with memory_session(monkeypatch, TABLES) as db:
        (user,) = await _seed(db, slug=GAME_ANAGRAM, prize_type='balance', prize_value='200', max_winners=5)
        await contest_attempt_service.create_pending_attempt(db, ROUND_ID, user.id)
        round_obj = await db.get(ContestRound, ROUND_ID)

        first = await contest_attempt_service.process_text_attempt(db, round_obj, user.id, 'vpn', 'ru')
        second = await contest_attempt_service.process_text_attempt(db, round_obj, user.id, 'vpn', 'ru')

        assert first.is_winner is True
        assert second.already_played is True
        assert [(a.answer, a.is_winner) for a in await _attempts(db)] == [('VPN', True)]
        assert [(t.type, t.amount_kopeks) for t in await _transactions(db)] == [('deposit', 200)]
        assert await _winners_count(db) == 1


async def test_second_answer_of_same_user_is_rejected(monkeypatch) -> None:
    async with memory_session(monkeypatch, TABLES) as db:
        (user,) = await _seed(db, slug=GAME_LOCKS, max_winners=5)

        first = await _answer(db, user, '3')
        with pytest.raises(HTTPException) as error:
            await _answer(db, user, '7')

        assert first.is_winner is False
        assert error.value.status_code == 400
        assert [(a.answer, a.is_winner) for a in await _attempts(db)] == [('locks_3', False)]
        assert await _winners_count(db) == 0
        assert await _transactions(db) == []


@pytest.mark.parametrize(
    ('slug', 'answer', 'wins'),
    [
        (GAME_SERVER, FLAGS[2], True),
        (GAME_SERVER, FLAGS[0], False),
        (GAME_EMOJI, 'Vpn', True),
        (GAME_ANAGRAM, 'PNV', False),
    ],
)
async def test_other_games_are_checked_against_round_payload(monkeypatch, slug: str, answer: str, wins: bool) -> None:
    async with memory_session(monkeypatch, TABLES) as db:
        (user,) = await _seed(db, slug=slug, prize_type='custom', prize_value='Sticker pack')

        result = await _answer(db, user, answer)

        assert result.is_winner is wins
        if wins:
            assert result.message == '🎉 Congratulations! You won! Sticker pack'
        assert await _winners_count(db) == int(wins)


def _comparable(game_data: dict) -> str:
    """Game data with the random shuffles undone."""
    data = dict(game_data)
    if 'flags' in data:
        data['flags'] = sorted(data['flags'])
    if data.get('input_type') == 'text' and 'question' in data:
        data['question'] = ' '.join(sorted(data['question'].split()))
    return json.dumps(data, sort_keys=True, ensure_ascii=False)


@pytest.mark.parametrize('slug', list(PAYLOADS))
async def test_game_data_does_not_depend_on_the_answer(monkeypatch, slug: str) -> None:
    async with memory_session(monkeypatch, TABLES) as db:
        (user,) = await _seed(db, slug=slug)
        shown = await contests_routes.get_contest_game(round_id=ROUND_ID, user=user, db=db)

        round_obj = await db.get(ContestRound, ROUND_ID)
        round_obj.payload = OTHER_SECRET_PAYLOADS[slug]
        await db.commit()
        shown_for_other_secret = await contests_routes.get_contest_game(round_id=ROUND_ID, user=user, db=db)

    assert shown.game_type == slug
    assert not {'secret', 'secret_idx', 'answer'} & set(shown.game_data)
    assert 'VPN' not in json.dumps(shown.game_data, ensure_ascii=False)
    assert _comparable(shown.game_data) == _comparable(shown_for_other_secret.game_data)


def _tariff(tariff_id: int, *, daily: bool = False) -> Tariff:
    return Tariff(
        id=tariff_id,
        name=f'T{tariff_id}',
        is_active=True,
        period_prices={'30': 10000},
        is_daily=daily,
        daily_price_kopeks=100 if daily else 0,
        device_limit=1,
        traffic_limit_gb=100,
    )


def _subscription(sub_id: int, *, days_left: int, daily: bool = False) -> list:
    """A subscription of user 1 on its own tariff, ``days_left`` full days ahead."""
    now = datetime.now(UTC)
    return [
        _tariff(sub_id, daily=daily),
        Subscription(
            id=sub_id,
            user_id=1,
            tariff_id=sub_id,
            status=SubscriptionStatus.ACTIVE.value,
            is_trial=False,
            start_date=now - timedelta(days=1),
            end_date=now + timedelta(days=days_left, hours=1),
            traffic_limit_gb=100,
            device_limit=1,
            remnawave_short_id=f'short{sub_id}',
        ),
    ]


def _live_cispay(sub_id: int) -> CisPaySubscription:
    return CisPaySubscription(
        owner_id=1,
        user_id=1,
        subscription_id=sub_id,
        shop_id='shop',
        checkout_id=f'checkout-{sub_id}',
        snapshot={},
        purpose='renewal',
        status='ACTIVE',
    )


def _multi_tariff(monkeypatch: pytest.MonkeyPatch, enabled: bool) -> None:
    monkeypatch.setattr(Settings, 'is_multi_tariff_enabled', lambda self: enabled)


@pytest.fixture
def lava_shift(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    shift = AsyncMock()
    monkeypatch.setattr('app.services.payment.lava.shift_lava_next_charge_after_manual_extension', shift)
    return shift


@pytest.fixture
def extended(monkeypatch: pytest.MonkeyPatch, lava_shift: AsyncMock) -> list[tuple[int, int]]:
    calls: list[tuple[int, int]] = []

    async def fake_extend(db, subscription, days, **kwargs):
        assert kwargs.get('commit') is False, 'the days are committed together with the attempt'
        calls.append((subscription.id, days))
        return subscription

    monkeypatch.setattr(attempt_module, 'extend_subscription', fake_extend)
    return calls


async def _seed_subscriptions(db, *subscriptions: list, live_cispay: tuple[int, ...] = ()) -> None:
    for rows in subscriptions:
        db.add_all(rows)
    await db.flush()
    db.add_all([_live_cispay(sub_id) for sub_id in live_cispay])
    await db.commit()


async def test_days_prize_extends_subscription_in_the_attempt_commit(monkeypatch, lava_shift) -> None:
    _multi_tariff(monkeypatch, False)
    async with memory_session(monkeypatch, TABLES) as db:
        (user,) = await _seed(db, slug=GAME_LOCKS, prize_type='days', prize_value='3')
        await _seed_subscriptions(db, _subscription(11, days_left=10))
        before = await db.scalar(select(Subscription.end_date).where(Subscription.id == 11))

        result = await _answer(db, user, '7')

        assert result.is_winner is True
        assert result.message == '🎉 Congratulations! You won! Subscription extended by 3 days'
        assert result.prize_error is None
        after = await db.scalar(select(Subscription.end_date).where(Subscription.id == 11))
        assert after - before == timedelta(days=3)
        lava_shift.assert_awaited_once_with(db, 11, 3)


async def test_days_prize_goes_to_subscription_without_live_autopay(monkeypatch, extended, lava_shift) -> None:
    _multi_tariff(monkeypatch, True)
    async with memory_session(monkeypatch, TABLES) as db:
        (user,) = await _seed(db, slug=GAME_LOCKS, prize_type='days', prize_value='3')
        await _seed_subscriptions(
            db,
            _subscription(11, days_left=40),
            _subscription(12, days_left=10),
            _subscription(13, days_left=90, daily=True),
            live_cispay=(11,),
        )

        result = await contest_attempt_service.submit_answer(
            db, round_id=ROUND_ID, user_id=user.id, answer='locks_7', language='ru'
        )

        assert result.is_winner is True
        assert result.message == '🎉 Победа! Бонус 3 дней зачислен! (подписка «T12»)'
        assert extended == [(12, 3)], 'the non-daily subscription without autopay comes first'
        lava_shift.assert_awaited_once_with(db, 12, 3)


async def test_days_prize_falls_back_to_daily_subscription(monkeypatch, extended) -> None:
    _multi_tariff(monkeypatch, True)
    async with memory_session(monkeypatch, TABLES) as db:
        (user,) = await _seed(db, slug=GAME_LOCKS, prize_type='days', prize_value='3')
        await _seed_subscriptions(
            db, _subscription(11, days_left=40), _subscription(13, days_left=1, daily=True), live_cispay=(11,)
        )

        result = await _answer(db, user, '7')

        assert result.is_winner is True
        assert extended == [(13, 3)]


async def test_days_prize_blocked_by_autopay_counts_win_without_prize(monkeypatch, extended) -> None:
    _multi_tariff(monkeypatch, False)
    async with memory_session(monkeypatch, TABLES) as db:
        first, second = await _seed(db, slug=GAME_LOCKS, prize_type='days', prize_value='3', max_winners=1, users=2)
        first_id, second_id = first.id, second.id
        await _seed_subscriptions(db, _subscription(11, days_left=5), live_cispay=(11,))

        with capture_logs() as records:
            result = await _answer(db, first, '7')
        bot_result = await contest_attempt_service.submit_answer(
            db, round_id=ROUND_ID, user_id=second_id, answer='locks_7', language='ru'
        )

        assert result.is_winner is True
        assert result.prize_error == 'autopay_blocked'
        assert result.message == (
            '🎉 Congratulations! You won! Prize not credited: autopay is enabled on your subscription. '
            'Please contact support.'
        )
        assert extended == []
        assert [(a.user_id, a.is_winner) for a in await _attempts(db)] == [(first_id, True), (second_id, False)]
        assert await _winners_count(db) == 1, 'the win takes the slot even without the prize'
        warnings = [r for r in records if r['log_level'] == 'warning']
        assert [(r['user_id'], r['round_id'], r['prize_type'], r['prize_value'], r['reason']) for r in warnings] == [
            (first_id, ROUND_ID, 'days', '3', 'autopay_blocked')
        ]
        assert bot_result.is_winner is False, 'the only slot is taken'


async def test_bot_message_explains_autopay_blocked_prize(monkeypatch, extended) -> None:
    _multi_tariff(monkeypatch, False)
    async with memory_session(monkeypatch, TABLES) as db:
        (user,) = await _seed(db, slug=GAME_BLITZ, prize_type='days', prize_value='3')
        await _seed_subscriptions(db, _subscription(11, days_left=5), live_cispay=(11,))

        result = await contest_attempt_service.submit_answer(
            db, round_id=ROUND_ID, user_id=user.id, answer='blitz', language='ru'
        )

        assert result.success is True
        assert result.is_winner is True
        assert result.retryable is False
        assert result.message == '🎉 Победа! Приз не начислен: на подписке включён автоплатёж. Напишите в поддержку.'


@pytest.mark.parametrize('multi_tariff', [False, True])
async def test_days_prize_without_subscription_is_not_credited(monkeypatch, extended, multi_tariff: bool) -> None:
    _multi_tariff(monkeypatch, multi_tariff)
    async with memory_session(monkeypatch, TABLES) as db:
        (user,) = await _seed(db, slug=GAME_LOCKS, prize_type='days', prize_value='3')

        result = await _answer(db, user, '7')

        assert result.is_winner is True
        assert result.prize_error == 'no_subscription'
        assert result.message == '🎉 Congratulations! You won! Prize not credited. Please contact support.'
        assert extended == []
        assert await _winners_count(db) == 1


@pytest.mark.parametrize(
    ('prize_type', 'raw', 'expected'),
    [
        ('days', '3', 3),
        ('days', ' 30 ', 30),
        ('days', '3650', 3650),
        ('days', '3651', None),
        ('days', '0', None),
        ('days', '-5', None),
        ('days', '+5', None),
        ('days', '²', None),
        ('days', '٣', None),
        ('days', '1.5', None),
        ('days', '', 1),
        ('days', None, 1),
        ('balance', '1550', 1550),
        ('balance', str(2**31 - 1), 2**31 - 1),
        ('balance', str(2**31), None),
        ('balance', '99999999999', None),
        ('custom', ' Sticker pack ', 'Sticker pack'),
        ('balance', '', None),
        ('balance', None, None),
        ('custom', '   ', None),
        ('custom', '', None),
        ('custom', 'x' * 51, None),
        ('traffic', '5', None),
    ],
)
def test_parse_prize_value(prize_type: str, raw: str | None, expected) -> None:
    assert attempt_module.parse_prize_value(prize_type, raw) == expected


@pytest.mark.parametrize(
    ('prize_type', 'prize_value', 'error'),
    [
        ('days', '²', 'invalid_value'),
        ('days', '0', 'invalid_value'),
        ('days', '-5', 'invalid_value'),
        ('days', '3651', 'invalid_value'),
        ('balance', '99999999999', 'invalid_value'),
        ('balance', 'abc', 'invalid_value'),
        ('balance', '1.5', 'invalid_value'),
        ('balance', '', 'invalid_value'),
        ('custom', '', 'invalid_value'),
        ('traffic', '5', 'unsupported'),
    ],
)
async def test_unusable_prize_counts_win_without_prize(
    monkeypatch, prize_type: str, prize_value: str, error: str
) -> None:
    async with memory_session(monkeypatch, TABLES) as db:
        (user,) = await _seed(db, slug=GAME_LOCKS, prize_type=prize_type, prize_value=prize_value)
        user_id = user.id

        with capture_logs() as records:
            result = await _answer(db, user, '7')

        assert result.is_winner is True
        assert result.prize_error == error
        assert result.message == '🎉 Congratulations! You won! Prize not credited. Please contact support.'
        assert [(a.answer, a.is_winner) for a in await _attempts(db)] == [('locks_7', True)]
        assert await _winners_count(db) == 1
        assert await _transactions(db) == []
        warnings = [r for r in records if r['log_level'] == 'warning']
        assert [(r['user_id'], r['round_id'], r['prize_type'], r['prize_value'], r['reason']) for r in warnings] == [
            (user_id, ROUND_ID, prize_type, prize_value, error)
        ]


async def test_bot_reports_unusable_prize_in_user_language(monkeypatch) -> None:
    async with memory_session(monkeypatch, TABLES) as db:
        (user,) = await _seed(db, slug=GAME_BLITZ, prize_type='balance', prize_value='-1')

        result = await contest_attempt_service.submit_answer(
            db, round_id=ROUND_ID, user_id=user.id, answer='blitz', language='en'
        )

        assert (result.success, result.is_winner, result.retryable) == (True, True, False)
        assert result.message == '🎉 You win! Prize not credited. Please contact support.'


async def test_attempt_and_prize_share_one_commit(monkeypatch) -> None:
    order: list[str] = []

    async def record_side_effects(*args, **kwargs) -> None:
        order.append('side effects')

    monkeypatch.setattr(attempt_module, 'emit_transaction_side_effects', record_side_effects)
    async with memory_session(monkeypatch, TABLES) as db:
        (user,) = await _seed(db, slug=GAME_LOCKS)
        real_commit = db.commit

        async def counted_commit() -> None:
            order.append('commit')
            await real_commit()

        monkeypatch.setattr(db, 'commit', counted_commit)
        result = await _answer(db, user, '7')

        assert result.is_winner is True
        assert order == ['commit', 'side effects']
        assert [(t.amount_kopeks, t.type) for t in await _transactions(db)] == [(500, 'deposit')]


def _lost_connection() -> OperationalError:
    return OperationalError('INSERT INTO transactions', {}, ConnectionResetError('connection lost'))


@pytest.mark.parametrize('surface', ['cabinet', 'bot'])
async def test_failure_after_commit_does_not_ask_to_resend(monkeypatch, surface: str) -> None:
    monkeypatch.setattr(attempt_module, 'emit_transaction_side_effects', AsyncMock(side_effect=_lost_connection()))
    async with memory_session(monkeypatch, TABLES) as db:
        (user,) = await _seed(db, slug=GAME_BLITZ, prize_value='300')
        user_id = user.id

        with capture_logs() as records:
            if surface == 'cabinet':
                result = await _answer(db, user, 'blitz')
            else:
                result = await contest_attempt_service.submit_answer(
                    db, round_id=ROUND_ID, user_id=user_id, answer='blitz', language='ru'
                )
                assert (result.success, result.retryable) == (True, False)

        assert result.is_winner is True
        assert [(t.user_id, t.amount_kopeks) for t in await _transactions(db)] == [(user_id, 300)]
        assert [(a.user_id, a.is_winner) for a in await _attempts(db)] == [(user_id, True)]
        assert await db.scalar(select(User.balance_kopeks).where(User.id == user_id)) == 300
        assert 'Contest prize follow-up failed after commit' in [r['event'] for r in records]


@pytest.mark.parametrize('failing', ['add_user_balance', 'create_transaction'])
async def test_transient_failure_before_commit_saves_nothing(monkeypatch, failing: str) -> None:
    real = getattr(attempt_module, failing)
    calls = 0

    async def flaky(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            if failing == 'add_user_balance':
                return False  # its locking read failed
            raise _lost_connection()
        return await real(*args, **kwargs)

    monkeypatch.setattr(attempt_module, failing, flaky)
    async with memory_session(monkeypatch, TABLES) as db:
        (user,) = await _seed(db, slug=GAME_LOCKS)
        user_id = user.id

        with pytest.raises(HTTPException) as error:
            await _answer(db, user, '7')

        assert error.value.status_code == 503
        assert await _attempts(db) == []
        assert await _winners_count(db) == 0
        assert await _transactions(db) == []
        assert await db.scalar(select(User.balance_kopeks).where(User.id == user_id)) == 0

        result = await _answer(db, await db.get(User, user_id), '7')

        assert result.is_winner is True
        assert [(t.user_id, t.amount_kopeks) for t in await _transactions(db)] == [(user_id, 500)]
        assert await db.scalar(select(User.balance_kopeks).where(User.id == user_id)) == 500


async def test_non_transient_prize_failure_records_win_without_prize(monkeypatch) -> None:
    monkeypatch.setattr(attempt_module, 'create_transaction', AsyncMock(side_effect=RuntimeError('unexpected')))
    async with memory_session(monkeypatch, TABLES) as db:
        (user,) = await _seed(db, slug=GAME_LOCKS)
        user_id = user.id

        with capture_logs() as records:
            result = await _answer(db, user, '7')

        assert result.is_winner is True
        assert result.prize_error == 'failed'
        assert result.message == '🎉 Congratulations! You won! Prize not credited. Please contact support.'
        assert [(a.answer, a.is_winner) for a in await _attempts(db)] == [('locks_7', True)]
        assert await _winners_count(db) == 1
        assert await _transactions(db) == []
        assert await db.scalar(select(User.balance_kopeks).where(User.id == user_id)) == 0, 'the credit is rolled back'
        assert [r['log_level'] for r in records if r['log_level'] in {'error', 'warning'}] == ['error', 'warning']


@pytest.mark.parametrize(
    ('slug', 'answer'),
    [(GAME_BLITZ, 'blitz\x00'), (GAME_CIPHER, 'v\x01pn'), (GAME_LOCKS, '7\x00'), (GAME_ANAGRAM, 'vp\nn')],
)
async def test_control_characters_are_rejected_without_attempt(monkeypatch, slug: str, answer: str) -> None:
    async with memory_session(monkeypatch, TABLES) as db:
        (user,) = await _seed(db, slug=slug)

        with pytest.raises(HTTPException) as error:
            await _answer(db, user, answer)

        assert (error.value.status_code, error.value.detail) == (400, 'Invalid answer format')
        assert await _attempts(db) == []


async def test_correct_answer_after_last_prize_is_explained(monkeypatch) -> None:
    async with memory_session(monkeypatch, TABLES) as db:
        (user,) = await _seed(db, slug=GAME_LOCKS, max_winners=1, winners_count=1)

        result = await contest_attempt_service.submit_answer(
            db, round_id=ROUND_ID, user_id=user.id, answer='locks_7', language='ru'
        )

        assert (result.success, result.is_winner, result.answer_correct) == (True, False, True)
        assert result.message == 'Все призы раунда уже разобраны — попробуйте в следующем раунде.'


async def test_bot_miss_text_follows_user_language(monkeypatch) -> None:
    async with memory_session(monkeypatch, TABLES) as db:
        (user,) = await _seed(db, slug=GAME_LOCKS)

        result = await contest_attempt_service.submit_answer(
            db, round_id=ROUND_ID, user_id=user.id, answer='locks_3', language='en'
        )

        assert result.is_winner is False
        assert result.message in {'Locked', 'Try again', 'No access'}


class _SessionFactory:
    """Stands in for ``AsyncSessionLocal`` and hands out the test session."""

    def __init__(self, db) -> None:
        self._db = db

    def __call__(self):
        return self

    async def __aenter__(self):
        return self._db

    async def __aexit__(self, *exc) -> None:
        return None


def _unwrapped(handler):
    while hasattr(handler, '__wrapped__'):
        handler = handler.__wrapped__
    return handler


def _waiting_state() -> AsyncMock:
    state = AsyncMock()
    state.get_data.return_value = {'contest_round_id': ROUND_ID}
    return state


async def test_bot_text_answer_can_be_resent_after_transient_failure(monkeypatch) -> None:
    real_credit = attempt_module.add_user_balance
    credit_calls = 0

    async def flaky_credit(*args, **kwargs):
        nonlocal credit_calls
        credit_calls += 1
        if credit_calls == 1:
            raise ConnectionResetError('connection lost')
        return await real_credit(*args, **kwargs)

    monkeypatch.setattr(attempt_module, 'add_user_balance', flaky_credit)
    handle_text_answer = _unwrapped(contest_handlers.handle_text_answer)
    async with memory_session(monkeypatch, TABLES) as db:
        (user,) = await _seed(db, slug=GAME_ANAGRAM, prize_type='balance', prize_value='200')
        await contest_attempt_service.create_pending_attempt(db, ROUND_ID, user.id)
        monkeypatch.setattr(contest_handlers, 'AsyncSessionLocal', _SessionFactory(db))
        state = _waiting_state()
        db_user = SimpleNamespace(id=user.id, language='ru')

        failed = SimpleNamespace(text='vpn', answer=AsyncMock())
        await handle_text_answer(failed, state, db_user, MagicMock())

        failed.answer.assert_awaited_once()
        assert 'Попробуйте' in failed.answer.await_args.args[0]
        state.clear.assert_not_awaited()
        assert [(a.answer, a.is_winner) for a in await _attempts(db)] == [(None, False)]

        resent = SimpleNamespace(text='vpn', answer=AsyncMock())
        await handle_text_answer(resent, state, db_user, MagicMock())

        assert resent.answer.await_args.args[0].startswith('🎉 Победа!')
        state.clear.assert_awaited_once()
        assert [(a.answer, a.is_winner) for a in await _attempts(db)] == [('VPN', True)]
        assert [(t.type, t.amount_kopeks) for t in await _transactions(db)] == [('deposit', 200)]
        assert await _winners_count(db) == 1


async def test_non_text_message_keeps_the_attempt_open(monkeypatch) -> None:
    handle_text_answer = _unwrapped(contest_handlers.handle_text_answer)
    async with memory_session(monkeypatch, TABLES) as db:
        (user,) = await _seed(db, slug=GAME_ANAGRAM)
        await contest_attempt_service.create_pending_attempt(db, ROUND_ID, user.id)
        monkeypatch.setattr(contest_handlers, 'AsyncSessionLocal', _SessionFactory(db))
        state = _waiting_state()
        db_user = SimpleNamespace(id=user.id, language='ru')

        sticker = SimpleNamespace(text=None, answer=AsyncMock())
        await handle_text_answer(sticker, state, db_user, MagicMock())

        sticker.answer.assert_awaited_once_with('Пришлите ответ текстом.')
        state.clear.assert_not_awaited()
        assert [(a.answer, a.is_winner) for a in await _attempts(db)] == [(None, False)]

        text = SimpleNamespace(text='vpn', answer=AsyncMock())
        await handle_text_answer(text, state, db_user, MagicMock())

        assert [(a.answer, a.is_winner) for a in await _attempts(db)] == [('VPN', True)]


async def test_bot_text_result_is_escaped_and_sent_after_leaving_the_state(monkeypatch) -> None:
    handle_text_answer = _unwrapped(contest_handlers.handle_text_answer)
    order: list[str] = []
    async with memory_session(monkeypatch, TABLES) as db:
        (user,) = await _seed(db, slug=GAME_ANAGRAM, prize_type='custom', prize_value='<VIP> & co')
        await contest_attempt_service.create_pending_attempt(db, ROUND_ID, user.id)
        monkeypatch.setattr(contest_handlers, 'AsyncSessionLocal', _SessionFactory(db))
        state = _waiting_state()
        state.clear.side_effect = lambda: order.append('clear')
        message = SimpleNamespace(text='vpn', answer=AsyncMock(side_effect=lambda *a, **k: order.append('answer')))

        await handle_text_answer(message, state, SimpleNamespace(id=user.id, language='ru'), MagicMock())

        assert message.answer.await_args.args[0] == '🎉 Победа! 🎁 &lt;VIP&gt; &amp; co'
        assert order == ['clear', 'answer']


@pytest.mark.parametrize(
    ('prize_type', 'prize_value', 'prize_days', 'prize_amount_kopeks'),
    [
        ('days', '3', 3, None),
        ('days', '', 1, None),
        ('days', '3651', None, None),
        ('balance', '50050', None, 50050),
        ('balance', '10.5', None, None),
        ('custom', 'Sticker pack', None, None),
        ('traffic', '5', None, None),
    ],
)
async def test_contest_list_reports_the_prize_as_it_is_paid(
    monkeypatch, prize_type: str, prize_value: str, prize_days, prize_amount_kopeks
) -> None:
    async with memory_session(monkeypatch, TABLES) as db:
        (user,) = await _seed(db, slug=GAME_LOCKS, prize_type=prize_type, prize_value=prize_value)

        (contest,) = await contests_routes.get_contests(user=user, db=db)

        assert (contest.prize_type, contest.prize_value) == (prize_type, prize_value)
        assert (contest.prize_days, contest.prize_amount_kopeks) == (prize_days, prize_amount_kopeks)


async def test_win_reports_the_credited_amount(monkeypatch, lava_shift) -> None:
    _multi_tariff(monkeypatch, False)
    async with memory_session(monkeypatch, TABLES) as db:
        first, second = await _seed(
            db, slug=GAME_BLITZ, prize_type='balance', prize_value='50050', users=2, max_winners=2
        )
        balance_win = await _answer(db, first, 'blitz')

        assert (balance_win.prize_days, balance_win.prize_amount_kopeks) == (None, 50050)

    async with memory_session(monkeypatch, TABLES) as db:
        (user,) = await _seed(db, slug=GAME_LOCKS, prize_type='days', prize_value='3')
        await _seed_subscriptions(db, _subscription(11, days_left=10))
        days_win = await _answer(db, user, '7')

        assert (days_win.prize_days, days_win.prize_amount_kopeks) == (3, None)

    async with memory_session(monkeypatch, TABLES) as db:
        (user,) = await _seed(db, slug=GAME_LOCKS, prize_type='days', prize_value='3')
        not_credited = await _answer(db, user, '7')

        assert not_credited.prize_error == 'no_subscription'
        assert (not_credited.prize_days, not_credited.prize_amount_kopeks) == (None, None)


async def test_single_tariff_days_prize_skips_disabled_subscription(monkeypatch, extended) -> None:
    _multi_tariff(monkeypatch, False)
    async with memory_session(monkeypatch, TABLES) as db:
        (user,) = await _seed(db, slug=GAME_LOCKS, prize_type='days', prize_value='3')
        tariff, subscription = _subscription(11, days_left=10)
        subscription.status = SubscriptionStatus.DISABLED.value
        await _seed_subscriptions(db, [tariff, subscription])

        result = await _answer(db, user, '7')

        assert result.is_winner is True
        assert result.prize_error == 'no_subscription'
        assert extended == []
        status = await db.scalar(select(Subscription.status).where(Subscription.id == 11))
        assert status == SubscriptionStatus.DISABLED.value


async def test_single_tariff_days_prize_revives_expired_subscription(monkeypatch, extended) -> None:
    _multi_tariff(monkeypatch, False)
    async with memory_session(monkeypatch, TABLES) as db:
        (user,) = await _seed(db, slug=GAME_LOCKS, prize_type='days', prize_value='3')
        tariff, subscription = _subscription(11, days_left=-5)
        subscription.status = SubscriptionStatus.EXPIRED.value
        await _seed_subscriptions(db, [tariff, subscription])

        result = await _answer(db, user, '7')

        assert result.prize_error is None
        assert extended == [(11, 3)]


@pytest.mark.parametrize('multi_tariff', [False, True])
@pytest.mark.parametrize('change', ['deleted', 'disabled'])
async def test_days_prize_rechecks_the_pick_under_the_lock(
    monkeypatch, extended, multi_tariff: bool, change: str
) -> None:
    """The pick is read before FOR UPDATE; a row deleted or disabled meanwhile is not credited."""
    _multi_tariff(monkeypatch, multi_tariff)
    async with memory_session(monkeypatch, TABLES) as db:
        (user,) = await _seed(db, slug=GAME_LOCKS, prize_type='days', prize_value='3')
        await _seed_subscriptions(db, _subscription(11, days_left=10))
        real_pick = attempt_module.ContestAttemptService._prize_subscriptions
        picks: list[list[int]] = []

        async def pick_then_change(self, session, user_id):
            ids = await real_pick(self, session, user_id)
            picks.append(ids)
            if len(picks) == 1:
                if change == 'deleted':
                    await session.execute(Subscription.__table__.delete().where(Subscription.id == 11))
                else:
                    await session.execute(
                        Subscription.__table__.update()
                        .where(Subscription.id == 11)
                        .values(status=SubscriptionStatus.DISABLED.value)
                    )
            return ids

        monkeypatch.setattr(attempt_module.ContestAttemptService, '_prize_subscriptions', pick_then_change)

        with capture_logs() as records:
            result = await _answer(db, user, '7')

        assert picks[0] == [11]
        assert result.is_winner is True
        assert result.prize_error == 'no_subscription'
        assert result.message == '🎉 Congratulations! You won! Prize not credited. Please contact support.'
        assert extended == []
        assert any(r['log_level'] == 'warning' and r.get('reason') == 'no_subscription' for r in records)


async def test_days_prize_moves_to_the_next_subscription_when_the_pick_is_gone(monkeypatch, extended) -> None:
    _multi_tariff(monkeypatch, True)
    async with memory_session(monkeypatch, TABLES) as db:
        (user,) = await _seed(db, slug=GAME_LOCKS, prize_type='days', prize_value='3')
        await _seed_subscriptions(db, _subscription(11, days_left=40), _subscription(12, days_left=10))
        real_pick = attempt_module.ContestAttemptService._prize_subscriptions
        calls = 0

        async def pick_then_disable_first(self, session, user_id):
            nonlocal calls
            calls += 1
            ids = await real_pick(self, session, user_id)
            if calls == 1:
                await session.execute(
                    Subscription.__table__.update()
                    .where(Subscription.id == 11)
                    .values(status=SubscriptionStatus.DISABLED.value)
                )
            return ids

        monkeypatch.setattr(attempt_module.ContestAttemptService, '_prize_subscriptions', pick_then_disable_first)

        result = await _answer(db, user, '7')

        assert result.prize_error is None
        assert extended == [(12, 3)]
