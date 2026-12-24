"""Решения владельца (утро 24.12) на настоящем PostgreSQL.

Рекуррент, тестовые платежи админа, поздний платёж, обратная публикация,
лимит билетов (в том числе при переносе), шифрование анкеты с ключом из БД,
текст согласия, подарки с лендинга от зарегистрированного покупателя.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import func, or_, select

from app.config import settings
from app.database.models import (
    AdminTestPayment,
    Base,
    GuestPurchase,
    Raffle,
    RaffleNotificationLog,
    RaffleParticipantProfile,
    RafflePaymentAward,
    RafflePiiKey,
    RaffleTicket,
    YooKassaPayment,
)
from app.services.raffle import accrual, annul, consent_page, lifecycle, pii, profile, views
from app.services.raffle.classifier import in_accrual_gap
from app.services.raffle.errors import RaffleConflict, RaffleValidation
from app.services.raffle.freeze import freeze_raffle
from app.services.raffle.test_payments import record_admin_test_payment
from tests.fixtures.postgres_db import postgres_session, postgres_sessions

from ._support import NOW, START, make_raffle, make_tx, user


pytestmark = pytest.mark.postgres

TABLES = list(Base.metadata.sorted_tables)


async def _tickets(db, raffle_id=None, *, status=None) -> int:
    query = select(func.count(RaffleTicket.id))
    if raffle_id is not None:
        query = query.where(RaffleTicket.raffle_id == raffle_id)
    if status is not None:
        query = query.where(RaffleTicket.status == status)
    return int(await db.scalar(query) or 0)


async def _users(db, *ids, **kwargs):
    for user_id in ids:
        db.add(user(user_id, **kwargs))
    await db.commit()


# --- №7: поздний платёж сгорает ---------------------------------------------------


async def test_late_tickets_are_burned_and_never_carried(postgres_database):
    async with postgres_session(postgres_database, TABLES) as db:
        await _users(db, 1)
        target = await make_raffle(
            db, status='draft', start=NOW, end=NOW + timedelta(days=5), draw=NOW + timedelta(days=6)
        )
        raffle = await make_raffle(db, carry_over_mode='carry', carry_over_target_id=target.id)
        await freeze_raffle(db, raffle.id, actor_user_id=None)
        await db.commit()
        tx = await make_tx(db, 1, 100_000)
        outcomes = await accrual.accrue_transaction(db, tx.id)
        assert outcomes[0].late and outcomes[0].ticket_status == 'burned'
        assert await _tickets(db, raffle.id, status='burned') == 5
        assert await db.scalar(select(func.count(RaffleNotificationLog.id))) == 0
        result = await lifecycle.complete(db, raffle.id, actor_user_id=1)
        await db.commit()
        assert result['moved'] == 0 and await _tickets(db, target.id) == 0


# --- №2: автосписания ---------------------------------------------------------------


@pytest.mark.parametrize(
    ('kwargs', 'description', 'recurrent'),
    [
        ({'external_id': 'cisrec:abc'}, None, True),
        ({'external_id': 'payhot:charge:7'}, None, True),
        ({'external_id': 'payhot:first:7'}, None, False),
        ({'method': 'platega', 'type_': 'subscription_payment'}, 'СБП-автопродление Platega', True),
        ({'method': 'lava', 'type_': 'subscription_payment'}, 'Автопродление Lava', True),
        ({'method': 'cashera', 'type_': 'subscription_payment'}, 'Автопродление Cashera Pay', True),
        ({'method': 'tribute'}, 'Автоплатёж Tribute: 500.0₽ (ID: x)', True),
        ({'method': 'tribute'}, 'Пополнение через Tribute: 500.0₽ (ID: x)', False),
        ({'method': 'platega', 'type_': 'subscription_payment'}, 'Оплата подписки', False),
        ({'method': 'platega', 'type_': 'subscription_payment'}, 'СБП-подписка Platega: первый платёж', False),
        ({'method': 'lava', 'type_': 'subscription_payment'}, 'Подписка Lava: первый платёж', False),
        ({'method': 'cashera', 'type_': 'subscription_payment'}, 'Первый платёж подписки Cashera Pay', False),
        ({'external_id': 'cisrec:first'}, 'CisPay: первый платёж подписки', False),
        ({'method': 'yookassa', 'external_id': 'yk-2'}, 'Автопополнение сохранённой картой YooKassa: 100 ₽', True),
        ({'method': 'yookassa', 'external_id': 'yk-1'}, None, False),
    ],
)
async def test_recurrent_classifier(postgres_database, kwargs, description, recurrent):
    async with postgres_session(postgres_database, TABLES) as db:
        await _users(db, 1)
        tx = await make_tx(db, 1, 100_000, **kwargs)
        if description:
            tx.description = description
            await db.commit()
        assert await accrual.is_recurrent_transaction(db, tx.id) is recurrent


async def test_yookassa_saved_card_topup_is_recurrent(postgres_database):
    async with postgres_session(postgres_database, TABLES) as db:
        await _users(db, 1)
        tx = await make_tx(db, 1, 100_000, external_id='yk-auto')
        db.add(
            YooKassaPayment(
                user_id=1,
                yookassa_payment_id='yk-auto',
                amount_kopeks=100_000,
                status='succeeded',
                metadata_json={'purpose': 'recurrent_topup'},
                transaction_id=tx.id,
            )
        )
        await db.commit()
        assert await accrual.is_recurrent_transaction(db, tx.id)


async def test_toggle_skips_recurrent_in_fast_path_and_reconcile(postgres_database):
    async with postgres_session(postgres_database, TABLES) as db:
        await _users(db, 1)
        counting = await make_raffle(db)
        skipping = await make_raffle(db, count_recurrent_payments=False)
        tx = await make_tx(db, 1, 100_000, external_id='cisrec:1')
        regular = await make_tx(db, 1, 100_000, external_id='ext-regular')
        assert {o.raffle_id for o in await accrual.accrue_transaction(db, tx.id)} == {counting.id}
        assert await accrual.reconcile_raffle(db, skipping) == 1
        awards = (
            (
                await db.execute(
                    select(RafflePaymentAward.transaction_id).where(RafflePaymentAward.raffle_id == skipping.id)
                )
            )
            .scalars()
            .all()
        )
        assert awards == [regular.id]
        assert await accrual.reconcile_raffle(db, skipping) == 0


# --- Тестовые платежи админа ---------------------------------------------------------


async def test_admin_test_payments_never_give_tickets(postgres_database):
    async with postgres_session(postgres_database, TABLES) as db:
        await _users(db, 1, 2)
        # Настройка «исключать админов» выключена — тестовый платёж всё равно без билетов.
        raffle = await make_raffle(db, exclude_admins=False, end=NOW + timedelta(days=1), draw=NOW + timedelta(days=2))
        precise = await make_tx(db, 1, 100_000, external_id='yk-test')
        db.add(
            YooKassaPayment(
                user_id=1,
                yookassa_payment_id='yk-test',
                amount_kopeks=100_000,
                status='succeeded',
                transaction_id=precise.id,
            )
        )
        await db.flush()
        local_id = await db.scalar(select(YooKassaPayment.id).where(YooKassaPayment.yookassa_payment_id == 'yk-test'))
        await record_admin_test_payment(db, method='yookassa', user_id=1, local_payment_id=local_id)
        await record_admin_test_payment(db, method='telegram_stars', user_id=1)
        await db.commit()
        mark_time = await db.scalar(select(func.min(AdminTestPayment.created_at)))
        stars = await make_tx(
            db, 1, 100_000, method='telegram_stars', external_id='st-1', paid_at=mark_time + timedelta(minutes=5)
        )
        other_user_stars = await make_tx(
            db, 2, 100_000, method='telegram_stars', external_id='st-2', paid_at=mark_time + timedelta(minutes=5)
        )
        same_admin_other_yookassa = await make_tx(db, 1, 100_000, external_id='yk-real')
        assert await accrual.accrue_transaction(db, precise.id) == []
        assert await accrual.accrue_transaction(db, stars.id) == []
        assert await accrual.reconcile_raffle(db, raffle) == 2
        awarded = set((await db.execute(select(RafflePaymentAward.transaction_id))).scalars().all())
        assert awarded == {other_user_stars.id, same_admin_other_yookassa.id}


async def test_admin_test_window_expires(postgres_database):
    async with postgres_session(postgres_database, TABLES) as db:
        await _users(db, 1)
        await make_raffle(db)
        await record_admin_test_payment(db, method='telegram_stars', user_id=1)
        await db.commit()
        mark = await db.scalar(select(AdminTestPayment))
        late = await make_tx(db, 1, 100_000, method='telegram_stars', paid_at=mark.expires_at + timedelta(minutes=1))
        assert await accrual.is_admin_test_transaction(db, late.id) is False


# --- №1: подарки с лендинга от зарегистрированного покупателя ---------------------------


def _gift(purchase_id, contact_type, contact_value, paid_at, **kwargs):
    values = {
        'id': purchase_id,
        'token': f'tok-{purchase_id}',
        'tariff_id': None,
        'period_days': 30,
        'amount_kopeks': 100_000,
        'contact_type': contact_type,
        'contact_value': contact_value,
        'payment_method': 'payhot_sbp_qr',
        'payment_id': f'pay-{purchase_id}',
        'is_gift': True,
        'status': 'paid',
        'paid_at': paid_at,
    }
    values.update(kwargs)
    return GuestPurchase(**values)


async def test_landing_gift_counts_only_for_verified_unique_email_buyer(postgres_database):
    async with postgres_session(postgres_database, TABLES) as db:
        old = START - timedelta(days=30)
        proven = {'email_verified': True, 'email_verification_source': 'cabinet', 'created_at': old}
        db.add_all(
            [
                user(1, email='Buyer@Example.org', **proven),
                user(2, username='gift_buyer', created_at=old),  # ник Telegram не сопоставляется
                user(3, email='late@example.org', **{**proven, 'created_at': NOW}),  # зарегистрировался позже
                user(4, email='unverified@example.org', created_at=old),
                user(5, email='Twin@Example.org', **proven),
                user(6, email='twin@example.org', **proven),  # два аккаунта на адрес — неоднозначно
                user(7, email='gone@example.org', status='deleted', **proven),
            ]
        )
        await db.commit()
        raffle = await make_raffle(db, excluded_payment_methods=[])
        paid = NOW - timedelta(days=2)
        contacts = [
            ('email', 'buyer@example.org'),
            ('telegram', '@Gift_Buyer'),
            ('email', 'late@example.org'),
            ('email', 'unverified@example.org'),
            ('email', 'twin@example.org'),
            ('email', 'gone@example.org'),
            ('email', 'nobody@example.org'),
        ]
        db.add_all([_gift(n, kind, value, paid) for n, (kind, value) in enumerate(contacts, start=1)])
        await db.commit()
        assert [o.user_id for o in await accrual.accrue_guest_gift(db, 1)] == [1]
        assert await accrual.reconcile_raffle(db, raffle) == 0
        awards = dict(
            (await db.execute(select(RafflePaymentAward.guest_purchase_id, RafflePaymentAward.user_id))).all()
        )
        assert awards == {1: 1}
        assert set((await db.execute(select(RafflePaymentAward.payment_method))).scalars().all()) == {'payhot'}


# --- №4: длинное окно сверки ------------------------------------------------------------


async def test_reconcile_finds_invoice_created_long_before_the_period(postgres_database):
    async with postgres_session(postgres_database, TABLES) as db:
        await _users(db, 1)
        start = NOW - timedelta(days=30)
        raffle = await make_raffle(db, start=start, end=NOW - timedelta(hours=1))
        await make_tx(db, 1, 100_000, created_at=start - timedelta(days=20), paid_at=start + timedelta(days=1))
        assert await accrual.reconcile_raffle(db, raffle) == 1


# --- №17: обратная публикация ------------------------------------------------------------


async def _paused(db, now):
    raffle = await make_raffle(db, end=now + timedelta(days=3), draw=now + timedelta(days=4))
    raffle.is_published = False
    raffle.unpublished_at = now - timedelta(days=3)
    await db.commit()
    return raffle


async def test_republish_choice_and_gaps(postgres_database):
    async with postgres_session(postgres_database, TABLES) as db:
        await _users(db, 1)
        now = datetime.now(UTC)
        raffle_id = (await _paused(db, now)).id
        missed = await make_tx(db, 1, 100_000, paid_at=now - timedelta(days=1))
        before = await make_tx(db, 1, 100_000, paid_at=now - timedelta(days=5))
        missed_paid_at, before_id, missed_id = missed.completed_at, before.id, missed.id
        with pytest.raises(RaffleConflict) as error:
            await lifecycle.set_published(db, raffle_id, True)
        assert error.value.code == 'catch_up_choice_required' and error.value.details['missed_payments'] == 1
        await db.rollback()
        raffle = await lifecycle.set_published(db, raffle_id, True, catch_up_missed=False)
        await db.commit()
        assert in_accrual_gap(raffle.accrual_gaps, missed_paid_at)
        assert await accrual.reconcile_raffle(db, raffle) == 1
        assert (await db.execute(select(RafflePaymentAward.transaction_id))).scalars().all() == [before_id]
        assert await accrual.accrue_transaction(db, missed_id) == []


async def test_republish_with_catch_up_accrues_missed(postgres_database):
    async with postgres_session(postgres_database, TABLES) as db:
        await _users(db, 1)
        now = datetime.now(UTC)
        raffle = await _paused(db, now)
        await make_tx(db, 1, 100_000, paid_at=now - timedelta(days=1))
        raffle = await lifecycle.set_published(db, raffle.id, True, catch_up_missed=True)
        await db.commit()
        assert not raffle.accrual_gaps
        assert await accrual.reconcile_raffle(db, raffle) == 1


async def test_republish_without_missed_still_closes_the_window(postgres_database):
    """Поздний вебхук с оплатой внутри окна выключения не должен дать билеты без решения админа."""
    async with postgres_session(postgres_database, TABLES) as db:
        await _users(db, 1)
        now = datetime.now(UTC)
        raffle = await _paused(db, now)
        raffle = await lifecycle.set_published(db, raffle.id, True)
        await db.commit()
        assert raffle.is_published and len(raffle.accrual_gaps) == 1
        delayed = await make_tx(db, 1, 100_000, paid_at=now - timedelta(days=1))
        assert await accrual.accrue_transaction(db, delayed.id) == []


async def test_unpublished_raffle_cannot_be_frozen(postgres_database):
    async with postgres_session(postgres_database, TABLES) as db:
        raffle = await make_raffle(db, published=False)
        with pytest.raises(RaffleConflict) as error:
            await freeze_raffle(db, raffle.id, actor_user_id=None)
        assert error.value.code == 'raffle_unpublished'


async def test_auto_freeze_skips_unpublished_and_warns(postgres_database, monkeypatch):
    from app.services.raffle import service as service_module, side_effects

    sent: list[str] = []

    async def fake_notify(text):
        sent.append(text)

    async with postgres_session(postgres_database, TABLES) as db:
        raffle = await make_raffle(db, published=False, auto_freeze_minutes_before_draw=60 * 24 * 7)

        from sqlalchemy.ext.asyncio import async_sessionmaker

        monkeypatch.setattr(
            'app.database.database.AsyncSessionLocal', async_sessionmaker(db.bind, expire_on_commit=False)
        )
        monkeypatch.setattr(side_effects, 'notify_admin_chat', fake_notify)
        service = service_module.RaffleService()
        await service._auto_freeze(datetime.now(UTC))
        await service._auto_freeze(datetime.now(UTC))
        await db.rollback()
        assert (await db.get(Raffle, raffle.id, populate_existing=True)).status == 'active'
        assert len(sent) == 1  # одно предупреждение за процесс, без повторов на каждом тике


# --- №18: лимит билетов --------------------------------------------------------------


async def test_ticket_cap_limits_accrual_and_restore(postgres_database):
    async with postgres_session(postgres_database, TABLES) as db:
        await _users(db, 1)
        raffle = await make_raffle(db, max_tickets_per_user=7)
        txs = [await make_tx(db, 1, 100_000, external_id=f'cap-{n}') for n in range(4)]
        counts = [o.tickets_count for tx in txs[:3] for o in await accrual.accrue_transaction(db, tx.id)]
        assert counts == [5, 2, 0]
        await annul.annul_for_transaction(db, txs[0].id, reason='payment_refund')
        await db.commit()
        assert await _tickets(db, raffle.id, status='active') == 2
        assert [o.tickets_count for o in await accrual.accrue_transaction(db, txs[3].id)] == [5]
        await annul.restore_for_transaction(db, txs[0].id, reason='payment_refund')
        await db.commit()
        assert await _tickets(db, raffle.id, status='active') == 7
        assert await _tickets(db, raffle.id, status='annulled') == 5


async def test_carry_over_respects_target_cap(postgres_database):
    async with postgres_session(postgres_database, TABLES) as db:
        await _users(db, 1)
        target = await make_raffle(
            db,
            status='draft',
            start=NOW,
            end=NOW + timedelta(days=5),
            draw=NOW + timedelta(days=6),
            max_tickets_per_user=3,
        )
        raffle = await make_raffle(db, carry_over_mode='carry', carry_over_target_id=target.id)
        tx = await make_tx(db, 1, 100_000)
        await accrual.accrue_transaction(db, tx.id)
        await freeze_raffle(db, raffle.id, actor_user_id=None)
        await db.commit()
        result = await lifecycle.complete(db, raffle.id, actor_user_id=1)
        await db.commit()
        assert result == {'moved': 3, 'burned': 2, 'burned_over_cap': 2}
        assert await _tickets(db, target.id) == 3
        assert await _tickets(db, raffle.id, status='burned') == 2


async def test_max_tickets_validation(postgres_database):
    async with postgres_session(postgres_database, TABLES) as db:
        raffle_id = (await make_raffle(db)).id
        for bad in (0, -1, True, 'x'):
            with pytest.raises(RaffleValidation) as error:
                await lifecycle.update_raffle(db, raffle_id, {'max_tickets_per_user': bad}, version=1, actor_user_id=1)
            assert error.value.code == 'invalid_max_tickets_per_user'
            await db.rollback()
        raffle = await lifecycle.update_raffle(
            db, raffle_id, {'max_tickets_per_user': 3, 'count_recurrent_payments': False}, version=1, actor_user_id=1
        )
        assert (raffle.max_tickets_per_user, raffle.count_recurrent_payments) == (3, False)


# --- №14: шифрование анкеты, ключ из БД ---------------------------------------------------


async def test_key_is_generated_once_and_profile_is_encrypted(postgres_database, monkeypatch):
    monkeypatch.setattr(settings, 'RAFFLE_PII_ENCRYPTION_KEY', None)
    async with postgres_session(postgres_database, TABLES) as db:
        member = user(1, username='ivan_petrov')
        db.add(member)
        await db.commit()
        await make_raffle(db, profile_mode='before_draw')
        await profile.save_profile(
            db, member, {'last_name': 'Иванов', 'phone': '8 999 123-45-67'}, pd_consent=True, source='test'
        )
        await db.commit()
        assert await db.scalar(select(func.count()).select_from(RafflePiiKey)) == 1
        row = await db.get(RaffleParticipantProfile, 1)
        assert row.last_name.startswith('enc1:') and 'Иванов' not in row.last_name
        shown = pii.view(row)
        assert (shown.last_name, shown.phone, shown.telegram_username) == ('Иванов', '+79991234567', 'ivan_petrov')
        await profile.save_profile(db, member, {'first_name': 'Иван'}, pd_consent=False, source='test')
        shown = pii.view(await db.get(RaffleParticipantProfile, 1))
        assert (shown.last_name, shown.first_name) == ('Иванов', 'Иван')
        for needle in ('+7 999 123 45 67', 'иванов'):
            found = await db.scalar(select(RaffleParticipantProfile.user_id).where(or_(*pii.search_conditions(needle))))
            assert found == 1


async def test_concurrent_first_use_creates_one_key(postgres_database, monkeypatch):
    monkeypatch.setattr(settings, 'RAFFLE_PII_ENCRYPTION_KEY', None)
    async with postgres_sessions(postgres_database, TABLES, count=4) as sessions:
        await asyncio.gather(*(pii.ensure_keyring(db) for db in sessions))
        cached = pii._cache['rows']
        assert await sessions[0].scalar(select(func.count()).select_from(RafflePiiKey)) == 1
        row = await sessions[0].get(RafflePiiKey, 1)
        assert cached == [(1, row.encryption_key, row.search_key)]


async def test_env_key_takes_precedence_and_db_key_still_decrypts(postgres_database, monkeypatch):
    from cryptography.fernet import Fernet

    monkeypatch.setattr(settings, 'RAFFLE_PII_ENCRYPTION_KEY', None)
    async with postgres_session(postgres_database, TABLES) as db:
        member = user(1)
        db.add(member)
        await db.commit()
        await make_raffle(db, profile_mode='before_draw')
        await profile.save_profile(
            db, member, {'last_name': 'Петров', 'phone': '+79990000001'}, pd_consent=True, source='t'
        )
        await db.commit()
        db_key_id = pii.current_key_id()
        phone_hash = (await db.get(RaffleParticipantProfile, 1)).phone_search_hash

        monkeypatch.setattr(settings, 'RAFFLE_PII_ENCRYPTION_KEY', Fernet.generate_key().decode())
        assert pii.current_key_id() != db_key_id
        row = await db.get(RaffleParticipantProfile, 1, populate_existing=True)
        assert pii.view(row).last_name == 'Петров'  # старым (БД) ключом
        assert await pii.reencrypt_profiles(db) == 1
        assert await pii.reencrypt_profiles(db) == 0
        row = await db.get(RaffleParticipantProfile, 1, populate_existing=True)
        assert row.pii_key_id == pii.current_key_id()
        # С ключом окружения ключ поиска выводится из него — хэши пересчитаны, поиск работает.
        assert row.phone_search_hash != phone_hash
        found = await db.scalar(
            select(RaffleParticipantProfile.user_id).where(or_(*pii.search_conditions('+79990000001')))
        )
        assert found == 1


async def test_plaintext_rows_are_encrypted_and_unknown_keys_not_overwritten(postgres_database, monkeypatch):
    from cryptography.fernet import Fernet

    monkeypatch.setattr(settings, 'RAFFLE_PII_ENCRYPTION_KEY', None)
    async with postgres_session(postgres_database, TABLES) as db:
        member = user(1)
        db.add_all([member, user(2)])
        await db.commit()
        db.add(RaffleParticipantProfile(user_id=2, last_name='Сидоров', phone='+79990000002'))
        foreign = Fernet(Fernet.generate_key())
        db.add(RaffleParticipantProfile(user_id=1, last_name='enc1:' + foreign.encrypt(b'x').decode(), pii_key_id='zz'))
        await db.commit()
        assert await pii.reencrypt_profiles(db) == 1  # открытая строка; чужой ключ пропущен
        assert pii.view(await db.get(RaffleParticipantProfile, 2, populate_existing=True)).last_name == 'Сидоров'
        await make_raffle(db, profile_mode='before_draw')
        assert pii.view(await db.get(RaffleParticipantProfile, 1)).unreadable
        with pytest.raises(pii.PiiKeyMissing):
            await profile.save_profile(db, member, {'first_name': 'Иван'}, pd_consent=False, source='t')


async def test_publishing_profile_raffle_needs_no_env_key(postgres_database, monkeypatch):
    monkeypatch.setattr(settings, 'RAFFLE_PII_ENCRYPTION_KEY', None)
    async with postgres_session(postgres_database, TABLES) as db:
        raffle = await make_raffle(db, profile_mode='before_draw', published=False)
        raffle = await lifecycle.set_published(db, raffle.id, True)
        assert raffle.is_published


# --- №12: согласие — юридическая страница ------------------------------------------------


async def test_consent_text_comes_from_legal_page(postgres_database):
    async with postgres_session(postgres_database, TABLES) as db:
        member = user(1)
        db.add(member)
        await db.commit()
        await make_raffle(db, profile_mode='before_draw')
        assert (await views.profile_view(db, member, 'ru'))['pd_consent_text'] is None
        await consent_page.upsert_page(db, 'ru', '<p>Согласие</p>', is_enabled=True)
        await consent_page.upsert_page(db, 'en', '<p>Consent</p>', is_enabled=False)
        await db.commit()
        data = await views.profile_view(db, member, 'en')  # en выключен → язык по умолчанию
        assert data['pd_consent_text'] == '<p>Согласие</p>'
        assert data['raffles_rules'][0]['pd_consent_text'] == '<p>Согласие</p>'


# --- Ключи: ключ окружения, восстановление бэкапа -------------------------------------------


async def test_env_key_derives_search_key_and_creates_no_db_row(postgres_database, monkeypatch):
    from cryptography.fernet import Fernet

    first, second = Fernet.generate_key().decode(), Fernet.generate_key().decode()
    monkeypatch.setattr(settings, 'RAFFLE_PII_ENCRYPTION_KEY', first)
    async with postgres_session(postgres_database, TABLES) as db:
        member = user(1)
        db.add(member)
        await db.commit()
        await make_raffle(db, profile_mode='before_draw')
        await profile.save_profile(
            db, member, {'last_name': 'Петров', 'phone': '+79990000001'}, pd_consent=True, source='t'
        )
        await db.commit()
        # Ключ окружения задан: в БД (и в бэкапах) нет ни ключа шифрования, ни ключа поиска.
        assert await db.scalar(select(func.count()).select_from(RafflePiiKey)) == 0
        row = await db.get(RaffleParticipantProfile, 1)
        expected = pii.derive_search_key(first.encode())
        assert pii._load_keys().search_key == expected
        old_hash, old_search_id = row.phone_search_hash, row.search_key_id

        # Ротация: новый ключ первым — фон перешифровывает и пересчитывает хэши поиска.
        monkeypatch.setattr(settings, 'RAFFLE_PII_ENCRYPTION_KEY', f'{second},{first}')
        assert await pii.reencrypt_profiles(db) == 1
        row = await db.get(RaffleParticipantProfile, 1, populate_existing=True)
        assert row.search_key_id != old_search_id and row.phone_search_hash != old_hash
        found = await db.scalar(
            select(RaffleParticipantProfile.user_id).where(or_(*pii.search_conditions('+79990000001')))
        )
        assert found == 1
        assert await pii.reencrypt_profiles(db) == 0


async def test_merge_restore_keeps_live_key_and_adds_backup_key(postgres_database, monkeypatch):
    from cryptography.fernet import Fernet

    from app.services.backup_service import BackupService

    monkeypatch.setattr(settings, 'RAFFLE_PII_ENCRYPTION_KEY', None)
    backup_key = Fernet.generate_key().decode()
    backup_ciphertext = 'enc1:' + Fernet(backup_key).encrypt('Сидоров'.encode()).decode()
    async with postgres_session(postgres_database, TABLES) as db:
        await pii.ensure_keyring(db)
        live = await db.get(RafflePiiKey, 1)
        live_key = live.encryption_key
        service = BackupService.__new__(BackupService)
        records = [{'id': 1, 'encryption_key': backup_key, 'search_key': live.search_key}]
        assert await service._restore_table_records(db, RafflePiiKey, 'raffle_pii_keys', records, False) == 1
        assert await service._restore_table_records(db, RafflePiiKey, 'raffle_pii_keys', records, False) == 0
        await db.commit()
        rows = (await db.execute(select(RafflePiiKey).order_by(RafflePiiKey.id))).scalars().all()
        assert [(r.id, r.encryption_key) for r in rows] == [(1, live_key), (2, backup_key)]
        await pii.ensure_keyring(db)
        assert pii.decrypt(backup_ciphertext) == 'Сидоров'  # ключ из бэкапа — для расшифровки
        assert pii.encrypt('x') and pii._load_keys().key_id == pii._fingerprint(live_key.encode())


async def test_full_replace_restore_returns_keys_created_after_backup(postgres_database, monkeypatch):
    """Полная замена схемы (psql с очисткой) не теряет ключ, созданный после бэкапа."""
    from cryptography.fernet import Fernet
    from sqlalchemy import delete
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from app.services import backup_service

    monkeypatch.setattr(settings, 'RAFFLE_PII_ENCRYPTION_KEY', None)
    async with postgres_session(postgres_database, TABLES) as db:
        await pii.ensure_keyring(db)
        live = await db.get(RafflePiiKey, 1)
        live_key, live_search = live.encryption_key, live.search_key
        monkeypatch.setattr(backup_service, 'AsyncSessionLocal', async_sessionmaker(db.bind, expire_on_commit=False))
        kept = await backup_service.BackupService._snapshot_raffle_pii_keys()
        # «Восстановление»: таблица заменена строкой из бэкапа.
        await db.execute(delete(RafflePiiKey))
        backup_key = Fernet.generate_key().decode()
        db.add(RafflePiiKey(id=1, encryption_key=backup_key, search_key=live_search))
        await db.commit()
        await backup_service.BackupService._return_raffle_pii_keys(kept)
        rows = (await db.execute(select(RafflePiiKey).order_by(RafflePiiKey.id))).scalars().all()
        assert [r.encryption_key for r in rows] == [backup_key, live_key]
        await pii.ensure_keyring(db)
        token = 'enc1:' + Fernet(live_key).encrypt(b'kept').decode()
        assert pii.decrypt(token) == 'kept'
