"""Анкета, заморозка и хэш, эфир (поиск, «один приз»), аннулирование и переразыгрыш, журнал."""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime, time, timedelta

import pytest
from sqlalchemy import select

from app.database.models import (
    RaffleDrawEntry,
    RaffleDrawEvent,
    RaffleNotificationLog,
    RafflePaymentAward,
    RafflePrize,
    RaffleTicket,
    RaffleWinner,
    UserRole,
)
from app.services.raffle import accrual, annul, freeze, lifecycle, live, notifications, pii, profile
from app.services.raffle.audit import chain_is_valid
from app.services.raffle.codes import normalize_lookup_input, snapshot_hash
from app.services.raffle.errors import RaffleConflict
from app.services.raffle.queue import accrual_tag, enqueue

from ._support import NOW, make_raffle, make_tx, raffle_db, user


FORBIDDEN_LIVE_KEYS = {
    'user_id',
    'telegram_id',
    'username',
    'first_name',
    'last_name',
    'middle_name',
    'phone',
    'email',
    'whatsapp',
    'amount_kopeks',
    'payment_method',
    'award_id',
    'ticket_id',
}


def _keys(value) -> set[str]:
    if isinstance(value, dict):
        return set(value) | set().union(*(_keys(v) for v in value.values())) if value else set()
    if isinstance(value, list):
        return set().union(*(_keys(v) for v in value)) if value else set()
    return set()


# --- Чистые функции -------------------------------------------------------------------


def test_snapshot_hash_reference_vector():
    expected = hashlib.sha256(b'1:AAAA-BBBB\n2:CCCC-DDDD').hexdigest()
    assert snapshot_hash([(2, 'CCCC-DDDD'), (1, 'AAAA-BBBB')]) == expected
    assert snapshot_hash([]) == hashlib.sha256(b'').hexdigest()


@pytest.mark.parametrize(
    ('raw', 'expected'),
    [('42', 42), (' 0042 ', 42), ('1 234', 1234), ('1,234', 1234), ('abc', None), ('', None), ('1234567890', None)],
)
def test_lookup_input_normalization(raw, expected):
    assert normalize_lookup_input(raw) == expected


@pytest.mark.parametrize(
    ('value', 'expected'),
    [('+7 999 123-45-67', '+79991234567'), ('89991234567', '+79991234567'), ('+491511234567', '+491511234567')],
)
def test_phone_normalization(value, expected):
    assert profile.normalize_phone(value) == expected


def test_profile_field_validation():
    config = profile.field_config(None)
    assert profile.normalize_field('telegram_username', '@good_name', config) == 'good_name'
    assert profile.normalize_field('last_name', 'Иванова-Петрова', config) == 'Иванова-Петрова'
    for field, value in (('telegram_username', 'abc'), ('last_name', 'R2D2'), ('phone', '12345')):
        with pytest.raises(profile.ProfileValidationError):
            profile.normalize_field(field, value, config)
    no_whatsapp = {**config, 'whatsapp': {'enabled': False, 'required': False}}
    with pytest.raises(profile.ProfileValidationError):
        profile.normalize_field('preferred_contact', 'whatsapp', no_whatsapp)


def test_reminder_send_time_respects_dst():
    raffle = type('R', (), {})()
    raffle.timezone = 'Europe/Berlin'
    raffle.draw_at = datetime(2026, 3, 30, 18, 0, tzinfo=UTC)  # после перехода на летнее время
    send_at = notifications.reminder_send_at(raffle, 3, time(12, 0))
    assert send_at == datetime(2026, 3, 27, 11, 0, tzinfo=UTC)  # ещё CET (+1)
    assert notifications.reminder_send_at(raffle, 0, time(12, 0)) == datetime(2026, 3, 30, 10, 0, tzinfo=UTC)


def test_render_keeps_unknown_placeholders():
    assert notifications.render('{name}: {unknown}', {'name': 'A'}) == 'A: {unknown}'


# --- Анкета и статусы билетов --------------------------------------------------------


async def test_profile_gating_before_draw(monkeypatch):
    async with raffle_db(monkeypatch) as db:
        member = user(1, username='member_one')
        db.add(member)
        raffle = await make_raffle(db, profile_mode='before_draw')
        tx = await make_tx(db, 1, 50_000)
        await accrual.accrue_transaction(db, tx.id)
        statuses = set((await db.execute(select(RaffleTicket.status))).scalars())
        assert statuses == {'pending_profile'}
        log_events = set((await db.execute(select(RaffleNotificationLog.event_key))).scalars())
        assert {'tickets_accrued', 'profile_missing'} <= log_events

        with pytest.raises(profile.ProfileValidationError):
            await profile.save_profile(db, member, {'first_name': 'Иван'}, pd_consent=False, source='test')
        await profile.save_profile(
            db,
            member,
            {'last_name': 'Иванов', 'first_name': 'Иван', 'phone': '+79991234567'},
            pd_consent=True,
            source='test',
        )
        await db.commit()
        # Без согласия с правилами анкета не полна.
        assert set((await db.execute(select(RaffleTicket.status))).scalars()) == {'pending_profile'}
        await profile.accept_rules(db, member, raffle, source='test')
        await db.commit()
        assert set((await db.execute(select(RaffleTicket.status))).scalars()) == {'active'}
        stored = await profile.get_profile(db, 1)
        assert pii.view(stored).telegram_username == 'member_one'  # подставлен ник из Telegram (шифрован)

        await profile.delete_profile(db, member, source='test')
        await db.commit()
        assert set((await db.execute(select(RaffleTicket.status))).scalars()) == {'pending_profile'}


async def test_at_handover_mode_tickets_are_active_immediately(monkeypatch):
    async with raffle_db(monkeypatch) as db:
        db.add(user(1))
        await make_raffle(db, profile_mode='at_handover')
        tx = await make_tx(db, 1, 50_000)
        await accrual.accrue_transaction(db, tx.id)
        assert set((await db.execute(select(RaffleTicket.status))).scalars()) == {'active'}


# --- Заморозка -----------------------------------------------------------------------------


async def _frozen_raffle(db, users=(1, 2, 3), **raffle_kwargs):
    for user_id in users:
        db.add(user(user_id))
    raffle = await make_raffle(db, thresholds=((50_000, 1),), **raffle_kwargs)
    for index, user_id in enumerate(users):
        await make_tx(db, user_id, 50_000, paid_at=NOW - timedelta(days=5, minutes=-index))
    await accrual.reconcile_raffle(db, raffle)
    db.add(RafflePrize(raffle_id=raffle.id, position=0, title_i18n={'ru': 'Приз'}, quantity=2))
    await db.commit()
    result = await freeze.freeze_raffle(db, raffle.id, actor_user_id=99)
    await db.commit()
    return raffle, result


async def test_freeze_numbers_are_continuous_and_hash_matches(monkeypatch):
    async with raffle_db(monkeypatch) as db:
        raffle, result = await _frozen_raffle(db)
        entries = (
            (
                await db.execute(
                    select(RaffleDrawEntry).where(RaffleDrawEntry.raffle_id == raffle.id).order_by('live_number')
                )
            )
            .scalars()
            .all()
        )
        assert [entry.live_number for entry in entries] == [1, 2, 3]
        assert [entry.user_id for entry in entries] == [1, 2, 3]  # порядок issued_at, id
        assert result.snapshot_hash == snapshot_hash((e.live_number, e.public_code) for e in entries)
        await db.refresh(raffle)
        assert (raffle.status, raffle.frozen_entries_count, raffle.snapshot_hash) == ('frozen', 3, result.snapshot_hash)
        assert await chain_is_valid(db, raffle.id)


async def test_freeze_excludes_admins_and_blocked(monkeypatch):
    async with raffle_db(monkeypatch) as db:
        db.add_all([user(1), user(2, status='blocked'), user(3)])
        await db.flush()
        db.add(UserRole(user_id=3, role_id=1, is_active=True))
        raffle = await make_raffle(db, thresholds=((50_000, 1),))
        for user_id in (1, 2, 3):
            await make_tx(db, user_id, 50_000)
        await accrual.reconcile_raffle(db, raffle)
        result = await freeze.freeze_raffle(db, raffle.id, actor_user_id=None)
        await db.commit()
        assert result.entries_count == 1 and result.excluded_users == 2


async def test_freeze_empty_raffle_and_too_early(monkeypatch):
    async with raffle_db(monkeypatch) as db:
        empty = await make_raffle(db)
        result = await freeze.freeze_raffle(db, empty.id, actor_user_id=None)
        await db.commit()
        assert result.entries_count == 0
        early = await make_raffle(db, end=NOW + timedelta(hours=1), draw=NOW + timedelta(days=1))
        with pytest.raises(RaffleConflict) as error:
            await freeze.freeze_raffle(db, early.id, actor_user_id=None)
        assert error.value.code == 'freeze_too_early'


# --- Эфир ---------------------------------------------------------------------------------


async def test_lookup_results_and_pii_free_payload(monkeypatch):
    async with raffle_db(monkeypatch) as db:
        raffle, _ = await _frozen_raffle(db)
        results = {}
        for raw in ('2', 'abc', '0', '99'):
            response = await live.lookup(db, raffle.id, actor_user_id=99, input_raw=raw)
            results[raw] = response
            assert not (_keys(response) & FORBIDDEN_LIVE_KEYS)
        await db.commit()
        assert results['2']['result'] == 'found' and results['2']['card']['live_number'] == 2
        assert results['abc']['result'] == 'not_a_number'
        assert results['0']['result'] == 'out_of_range' and results['99']['result'] == 'out_of_range'
        state = await live.live_state(db, raffle.id, 'ru')
        assert not (_keys(state) & FORBIDDEN_LIVE_KEYS)
        assert state['range'] == {'min': 1, 'max': 3}


async def _fix(db, raffle, number, prize_id, actor=99, slot_no=None):
    found = await live.lookup(db, raffle.id, actor_user_id=actor, input_raw=str(number))
    winner = await live.fix_winner(
        db, raffle.id, actor_user_id=actor, lookup_id=found['lookup_id'], prize_id=prize_id, slot_no=slot_no
    )
    await db.commit()
    return found, winner


async def test_one_prize_per_user_enforced_at_lookup_and_fix(monkeypatch):
    async with raffle_db(monkeypatch) as db:
        db.add(user(1))
        raffle = await make_raffle(db, thresholds=((50_000, 2),))
        await make_tx(db, 1, 50_000)
        await accrual.reconcile_raffle(db, raffle)
        prize = RafflePrize(raffle_id=raffle.id, position=0, title_i18n={'ru': 'Приз'}, quantity=2)
        db.add(prize)
        await db.commit()
        await freeze.freeze_raffle(db, raffle.id, actor_user_id=99)
        await db.commit()

        await _fix(db, raffle, 1, prize.id)
        second = await live.lookup(db, raffle.id, actor_user_id=99, input_raw='2')
        assert second['result'] == 'owner_already_won' and second['card'] is None
        with pytest.raises(RaffleConflict) as error:
            await live.fix_winner(db, raffle.id, actor_user_id=99, lookup_id=second['lookup_id'], prize_id=prize.id)
        assert error.value.code == 'owner_already_won' and error.value.details.get('persist')
        await db.commit()  # журнал отказа сохраняется
        rejected = await db.scalar(
            select(RaffleDrawEvent).where(RaffleDrawEvent.action == 'winner_fixed', RaffleDrawEvent.result != 'found')
        )
        assert rejected is not None
        assert await chain_is_valid(db, raffle.id)


async def test_slot_taken_ticket_won_and_revoke_sets_redraw(monkeypatch):
    async with raffle_db(monkeypatch) as db:
        raffle, _ = await _frozen_raffle(db)
        prize = await db.scalar(select(RafflePrize))
        prize_id = prize.id
        _, winner = await _fix(db, raffle, 1, prize.id, slot_no=1)
        winner_id, ticket_id, raffle_id = winner.id, winner.ticket_id, raffle.id
        again = await live.lookup(db, raffle.id, actor_user_id=99, input_raw='1')
        assert again['result'] == 'ticket_already_won'
        other = await live.lookup(db, raffle.id, actor_user_id=99, input_raw='2')
        with pytest.raises(RaffleConflict) as error:
            await live.fix_winner(
                db, raffle.id, actor_user_id=99, lookup_id=other['lookup_id'], prize_id=prize.id, slot_no=1
            )
        assert error.value.code == 'slot_taken'
        await db.rollback()

        await live.revoke_winner(db, raffle_id, winner_id, actor_user_id=99, reason='mistake')
        await db.commit()
        raffle = await live.get_raffle(db, raffle_id)
        state = await live.live_state(db, raffle_id, 'ru')
        assert state['prizes'][0]['slots'][0] == {
            'slot_no': 1,
            'winner_id': None,
            'live_number': None,
            'needs_redraw': True,
        }
        ticket = await db.get(RaffleTicket, ticket_id)
        assert ticket.status == 'active'
        # Новый победитель в слот снимает needs_redraw.
        await _fix(db, raffle, 3, prize_id, slot_no=1)
        state = await live.live_state(db, raffle_id, 'ru')
        assert state['prizes'][0]['slots'][0]['live_number'] == 3
        assert state['prizes'][0]['slots'][0]['needs_redraw'] is False


async def test_contacts_only_for_latest_lookup(monkeypatch):
    async with raffle_db(monkeypatch) as db:
        raffle, _ = await _frozen_raffle(db)
        first = await live.lookup(db, raffle.id, actor_user_id=99, input_raw='1')
        contacts = await live.lookup_contacts(db, raffle.id, first['lookup_id'], actor_user_id=99)
        assert contacts['has_profile'] is False and contacts['contact_links']['telegram'] is None
        await live.lookup(db, raffle.id, actor_user_id=99, input_raw='2')
        with pytest.raises(RaffleConflict) as error:
            await live.lookup_contacts(db, raffle.id, first['lookup_id'], actor_user_id=99)
        assert error.value.code == 'lookup_superseded'


async def test_fix_requires_fresh_own_lookup(monkeypatch):
    async with raffle_db(monkeypatch) as db:
        raffle, _ = await _frozen_raffle(db)
        prize = await db.scalar(select(RafflePrize))
        raffle_id, prize_id = raffle.id, prize.id
        found = await live.lookup(db, raffle_id, actor_user_id=99, input_raw='1')
        await db.commit()
        with pytest.raises(Exception) as other_admin:
            await live.fix_winner(db, raffle_id, actor_user_id=7, lookup_id=found['lookup_id'], prize_id=prize_id)
        assert other_admin.value.code == 'lookup_not_found'
        await db.rollback()
        monkeypatch.setattr(live, '_lookup_ttl', lambda: timedelta(seconds=-1))
        with pytest.raises(RaffleConflict) as expired:
            await live.fix_winner(db, raffle_id, actor_user_id=99, lookup_id=found['lookup_id'], prize_id=prize_id)
        assert expired.value.code == 'lookup_expired'


# --- Аннулирование ---------------------------------------------------------------------


async def test_annul_before_freeze_writes_tombstones(monkeypatch):
    async with raffle_db(monkeypatch) as db:
        db.add(user(1))
        accruing = await make_raffle(db)
        unpublished = await make_raffle(db, published=False)
        tx = await make_tx(db, 1, 100_000, external_id='r1')
        await accrual.accrue_transaction(db, tx.id)
        result = await annul.annul_for_transaction(db, tx.id, reason='payment_refund')
        await db.commit()
        assert result.awards_annulled == 1 and result.tickets_annulled == 5 and result.tombstones == 1
        assert set((await db.execute(select(RaffleTicket.status))).scalars()) == {'annulled'}
        # Возвращённый платёж больше не начисляется ни сверкой, ни после публикации.
        unpublished.is_published = True
        await db.commit()
        assert await accrual.reconcile_raffle(db, accruing) == 0
        assert await accrual.reconcile_raffle(db, unpublished) == 0
        assert 'ticket_annulled' in set((await db.execute(select(RaffleNotificationLog.event_key))).scalars())


async def test_annul_after_freeze_excludes_number_and_revokes_win(monkeypatch):
    async with raffle_db(monkeypatch) as db:
        raffle, before = await _frozen_raffle(db)
        prize = await db.scalar(select(RafflePrize))
        _, winner = await _fix(db, raffle, 2, prize.id)
        award = await db.scalar(select(RafflePaymentAward).where(RafflePaymentAward.user_id == 2))
        result = await annul.annul_for_transaction(db, award.transaction_id, reason='payment_disputed')
        await db.commit()
        assert result.winners_revoked == [winner.id]
        await db.refresh(winner)
        assert (winner.status, winner.revoked_reason, winner.needs_redraw) == ('revoked', 'payment_disputed', True)
        entry = await db.get(RaffleDrawEntry, (raffle.id, 2))
        assert entry.excluded_reason == 'payment_disputed'
        lookup = await live.lookup(db, raffle.id, actor_user_id=99, input_raw='2')
        assert lookup['result'] == 'excluded'
        await db.refresh(raffle)
        # N и хэш не меняются: номер остаётся «дырой».
        assert raffle.frozen_entries_count == 3 and raffle.snapshot_hash == before.snapshot_hash
        state = await live.live_state(db, raffle.id, 'ru')
        assert state['excluded_numbers'] == [2] and state['prizes'][0]['slots'][0]['needs_redraw'] is True
        assert await chain_is_valid(db, raffle.id)


async def test_refund_reversed_restores_before_freeze_only(monkeypatch):
    async with raffle_db(monkeypatch) as db:
        db.add(user(1))
        raffle = await make_raffle(db)
        tx = await make_tx(db, 1, 100_000)
        await accrual.accrue_transaction(db, tx.id)
        await annul.annul_for_transaction(db, tx.id, reason='payment_refund')
        await db.commit()
        assert await annul.restore_for_transaction(db, tx.id, reason='payment_refund') == 1
        await db.commit()
        assert set((await db.execute(select(RaffleTicket.status))).scalars()) == {'active'}
        award = await db.scalar(select(RafflePaymentAward).where(RafflePaymentAward.raffle_id == raffle.id))
        assert award.status == 'active'


# --- Завершение и перенос ----------------------------------------------------------------


async def test_complete_carries_to_explicit_target_otherwise_burns(monkeypatch):
    async with raffle_db(monkeypatch) as db:
        raffle, _ = await _frozen_raffle(db, carry_over_mode='carry')
        target = await make_raffle(db, status='draft', published=False)
        prize = await db.scalar(select(RafflePrize))
        await _fix(db, raffle, 1, prize.id)
        outcome = await lifecycle.complete(db, raffle.id, actor_user_id=99, carry_over_target_id=target.id)
        await db.commit()
        assert outcome == {'moved': 2, 'burned': 0, 'burned_over_cap': 0}
        # Выигравший билет не переносится (winner_carry_over_mode=burn), но и «сгорел» не показывает.
        left = (await db.execute(select(RaffleTicket).where(RaffleTicket.raffle_id == raffle.id))).scalars().all()
        assert [t.status for t in left] == ['won']
        moved = (await db.execute(select(RaffleTicket).where(RaffleTicket.raffle_id == target.id))).scalars().all()
        assert len(moved) == 2 and {t.origin_raffle_id for t in moved} == {raffle.id}
        # Эфирные номера прошлого розыгрыша сохраняются.
        assert len((await db.execute(select(RaffleDrawEntry).where(RaffleDrawEntry.raffle_id == raffle.id))).all()) == 3

        other, _ = await _frozen_raffle(db, users=(4,), carry_over_mode='carry')
        outcome = await lifecycle.complete(db, other.id, actor_user_id=99)
        # Без цели переноса живые билеты сгорают (окно общее: билеты всех четырёх платежей).
        assert outcome == {'moved': 0, 'burned': 4, 'burned_over_cap': 0}


# --- Очередь уведомлений ----------------------------------------------------------------


async def test_enqueue_dedupes_and_coalesces_accruals(monkeypatch):
    async with raffle_db(monkeypatch) as db:
        db.add(user(1))
        raffle = await make_raffle(db)
        tag = accrual_tag(NOW)
        assert await enqueue(db, raffle.id, 1, 'tickets_accrued', tag) == 2  # telegram + email
        assert await enqueue(db, raffle.id, 1, 'tickets_accrued', tag) == 0
        assert await enqueue(db, raffle.id, 1, 'winner', 'win:w1') == 0  # выключено по умолчанию
        await db.commit()


async def test_dispatch_sends_both_channels_once(monkeypatch):
    sent = []

    async def fake_tg(bot, member, text, raffle_id):
        sent.append(('tg', member.id, text))
        return 'sent', None

    async def fake_email(member, title, text):
        sent.append(('email', member.id, text))
        return 'sent', None

    monkeypatch.setattr(notifications, '_send_telegram', fake_tg)
    monkeypatch.setattr(notifications, '_send_email', fake_email)
    async with raffle_db(monkeypatch) as db:
        db.add(user(1, email='a@example.com', email_verified=True))
        raffle = await make_raffle(db)
        tx = await make_tx(db, 1, 100_000)
        await accrual.accrue_transaction(db, tx.id)
        assert await notifications.dispatch_pending(db, bot=None) == 2
        assert await notifications.dispatch_pending(db, bot=None) == 0
        assert {channel for channel, _, _ in sent} == {'tg', 'email'}
        assert '5' in sent[0][2]
        statuses = set((await db.execute(select(RaffleNotificationLog.status))).scalars())
        assert statuses == {'sent'}
        assert raffle.id


async def test_reminders_scheduled_once_in_window(monkeypatch):
    async with raffle_db(monkeypatch) as db:
        db.add(user(1))
        draw = datetime(2030, 1, 10, 18, 0, tzinfo=UTC)
        raffle = await make_raffle(db, draw=draw)
        await make_tx(db, 1, 50_000)
        await accrual.reconcile_raffle(db, raffle)
        notifications._scheduled.clear()
        due = datetime(2030, 1, 7, 12, 30, tzinfo=UTC)  # D-3, 12:00 + 30 мин
        assert await notifications.schedule_reminders(db, now=due) == 2
        notifications._scheduled.clear()
        assert await notifications.schedule_reminders(db, now=due) == 0  # дедуп в БД
        late = datetime(2030, 1, 7, 19, 0, tzinfo=UTC)  # окно 6 ч прошло
        notifications._scheduled.clear()
        assert await notifications.schedule_reminders(db, now=late) == 0


async def test_winner_unique_indexes_exist():
    names = {index.name for index in RaffleWinner.__table__.indexes if index.unique}
    assert names == {
        'uq_raffle_winners_confirmed_ticket',
        'uq_raffle_winners_confirmed_slot',
        'uq_raffle_winners_confirmed_user',
    }
