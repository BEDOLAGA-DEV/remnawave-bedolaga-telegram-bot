"""Решения владельца (утро 24.12): рекуррент, поздний платёж, догонка, лимит, Apple, анкета."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import func, or_, select

from app.config import settings
from app.database.models import (
    RaffleNotificationLog,
    RaffleParticipantProfile,
    RafflePaymentAward,
    RaffleTicket,
    Transaction,
    YooKassaPayment,
)
from app.services.raffle import accrual, annul, consent_page, lifecycle, pii, profile, views
from app.services.raffle.classifier import in_accrual_gap, is_reissued_credit, transaction_is_candidate
from app.services.raffle.errors import RaffleConflict, RaffleValidation
from app.services.raffle.freeze import freeze_raffle

from ._support import END, NOW, START, make_raffle, make_tx, raffle_db, user


async def _tickets(db, raffle_id=None, *, status=None) -> int:
    query = select(func.count(RaffleTicket.id))
    if raffle_id is not None:
        query = query.where(RaffleTicket.raffle_id == raffle_id)
    if status is not None:
        query = query.where(RaffleTicket.status == status)
    return int(await db.scalar(query) or 0)


# --- №7: поздний платёж сгорает ---------------------------------------------------


async def test_late_tickets_are_burned_and_never_carried(monkeypatch):
    async with raffle_db(monkeypatch) as db:
        db.add(user(1))
        target = await make_raffle(
            db, status='draft', start=NOW, end=NOW + timedelta(days=5), draw=NOW + timedelta(days=6)
        )
        raffle = await make_raffle(db, carry_over_mode='carry', carry_over_target_id=target.id)
        await freeze_raffle(db, raffle.id, actor_user_id=None)
        await db.commit()
        tx = await make_tx(db, 1, 100_000)
        await accrual.accrue_transaction(db, tx.id)
        assert await _tickets(db, raffle.id, status='burned') == 5
        # О сгоревших билетах уведомление о начислении не уходит.
        assert await db.scalar(select(func.count(RaffleNotificationLog.id))) == 0
        result = await lifecycle.complete(db, raffle.id, actor_user_id=1)
        await db.commit()
        assert result['moved'] == 0
        assert await _tickets(db, target.id) == 0


# --- №2: автосписания провайдеров ----------------------------------------------------


@pytest.mark.parametrize(
    ('kwargs', 'recurrent'),
    [
        ({'external_id': 'cisrec:abc'}, True),
        ({'external_id': 'payhot:charge:7'}, True),
        ({'external_id': 'payhot:first:7'}, False),  # первый платёж подтверждает сам пользователь
        ({'method': 'platega', 'type_': 'subscription_payment', 'description': 'СБП-автопродление Platega'}, True),
        ({'method': 'lava', 'type_': 'subscription_payment', 'description': 'Автопродление Lava'}, True),
        ({'method': 'cashera', 'type_': 'subscription_payment', 'description': 'Автопродление Cashera Pay'}, True),
        ({'method': 'platega', 'type_': 'subscription_payment', 'description': 'Оплата подписки'}, False),
        ({'method': 'yookassa', 'external_id': 'yk-1'}, False),
    ],
)
async def test_recurrent_classifier(monkeypatch, kwargs, recurrent):
    async with raffle_db(monkeypatch) as db:
        db.add(user(1))
        await db.commit()
        description = kwargs.pop('description', None)
        tx = await make_tx(db, 1, 100_000, **kwargs)
        if description:
            tx.description = description
            await db.commit()
        assert await accrual.is_recurrent_transaction(db, tx.id) is recurrent


async def test_yookassa_saved_card_topup_is_recurrent(monkeypatch):
    async with raffle_db(monkeypatch) as db:
        db.add(user(1))
        await db.commit()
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


async def test_raffle_toggle_skips_recurrent_in_fast_path_and_reconcile(monkeypatch):
    async with raffle_db(monkeypatch) as db:
        db.add(user(1))
        counting = await make_raffle(db)
        skipping = await make_raffle(db, count_recurrent_payments=False)
        tx = await make_tx(db, 1, 100_000, external_id='cisrec:1')
        manual = await make_tx(db, 1, 100_000, external_id='ext-regular')
        outcomes = await accrual.accrue_transaction(db, tx.id)
        assert {o.raffle_id for o in outcomes} == {counting.id}
        assert await accrual.reconcile_raffle(db, skipping) == 1  # только обычный платёж
        awards = (
            (
                await db.execute(
                    select(RafflePaymentAward.transaction_id).where(RafflePaymentAward.raffle_id == skipping.id)
                )
            )
            .scalars()
            .all()
        )
        assert awards == [manual.id]
        assert await accrual.reconcile_raffle(db, skipping) == 0


# --- №1: повторное зачисление Apple не даёт билетов ---------------------------------


async def test_apple_refund_reversal_credit_is_not_a_new_payment(monkeypatch):
    async with raffle_db(monkeypatch) as db:
        db.add(user(1))
        raffle = await make_raffle(db, excluded_payment_methods=[])
        reversal = await make_tx(db, 1, 100_000, method='apple_iap', external_id=None)
        purchase = await make_tx(db, 1, 100_000, method='apple_iap', external_id='apple-1')
        assert is_reissued_credit(reversal) and not transaction_is_candidate(reversal)
        assert transaction_is_candidate(purchase)
        assert await accrual.reconcile_raffle(db, raffle) == 1
        award = await db.scalar(select(RafflePaymentAward))
        assert award.transaction_id == purchase.id


# --- №17: обратная публикация с выбором догонки --------------------------------------


async def _paused_raffle(db, now):
    raffle = await make_raffle(db, end=now + timedelta(days=3), draw=now + timedelta(days=4))
    raffle.is_published = False
    raffle.unpublished_at = now - timedelta(days=3)
    await db.commit()
    return raffle


async def test_republish_without_choice_asks_when_payments_were_missed(monkeypatch):
    async with raffle_db(monkeypatch) as db:
        db.add(user(1))
        now = datetime.now(UTC)
        raffle = await _paused_raffle(db, now)
        await make_tx(db, 1, 100_000, paid_at=now - timedelta(days=1))
        with pytest.raises(RaffleConflict) as error:
            await lifecycle.set_published(db, raffle.id, True)
        assert error.value.code == 'catch_up_choice_required'
        assert error.value.details['missed_payments'] == 1
        await db.rollback()


async def test_republish_without_catch_up_records_gap(monkeypatch):
    async with raffle_db(monkeypatch) as db:
        db.add(user(1))
        now = datetime.now(UTC)
        raffle = await _paused_raffle(db, now)
        missed = await make_tx(db, 1, 100_000, paid_at=now - timedelta(days=1))
        before = await make_tx(db, 1, 100_000, paid_at=now - timedelta(days=5))
        raffle = await lifecycle.set_published(db, raffle.id, True, catch_up_missed=False)
        await db.commit()
        assert raffle.is_published and raffle.unpublished_at is None
        assert in_accrual_gap(raffle.accrual_gaps, missed.completed_at)
        assert not in_accrual_gap(raffle.accrual_gaps, before.completed_at)
        assert await accrual.reconcile_raffle(db, raffle) == 1
        awards = (await db.execute(select(RafflePaymentAward.transaction_id))).scalars().all()
        assert awards == [before.id]
        # Быстрый путь тоже не начисляет за окно выключения.
        assert await accrual.accrue_transaction(db, missed.id) == []


async def test_republish_with_catch_up_accrues_missed(monkeypatch):
    async with raffle_db(monkeypatch) as db:
        db.add(user(1))
        now = datetime.now(UTC)
        raffle = await _paused_raffle(db, now)
        await make_tx(db, 1, 100_000, paid_at=now - timedelta(days=1))
        raffle = await lifecycle.set_published(db, raffle.id, True, catch_up_missed=True)
        await db.commit()
        assert not raffle.accrual_gaps
        assert await accrual.reconcile_raffle(db, raffle) == 1


async def test_unpublish_records_moment_and_republish_without_missed_is_silent(monkeypatch):
    async with raffle_db(monkeypatch) as db:
        now = datetime.now(UTC)
        raffle = await make_raffle(db, end=now + timedelta(days=3), draw=now + timedelta(days=4))
        raffle = await lifecycle.set_published(db, raffle.id, False)
        await db.commit()
        assert raffle.unpublished_at is not None
        raffle = await lifecycle.set_published(db, raffle.id, True)
        await db.commit()
        assert raffle.is_published and not raffle.accrual_gaps


# --- №18: лимит билетов на человека ------------------------------------------------


async def test_ticket_cap_limits_accrual_and_restore(monkeypatch):
    async with raffle_db(monkeypatch) as db:
        db.add(user(1))
        raffle = await make_raffle(db, max_tickets_per_user=7)
        first = await make_tx(db, 1, 100_000, external_id='a')
        second = await make_tx(db, 1, 100_000, external_id='b')
        third = await make_tx(db, 1, 100_000, external_id='c')
        assert [o.tickets_count for o in await accrual.accrue_transaction(db, first.id)] == [5]
        assert [o.tickets_count for o in await accrual.accrue_transaction(db, second.id)] == [2]
        assert [o.tickets_count for o in await accrual.accrue_transaction(db, third.id)] == [0]
        assert await _tickets(db, raffle.id, status='active') == 7

        # Возврат первого платежа освобождает место, но уже выданное не доначисляется.
        await annul.annul_for_transaction(db, first.id, reason='payment_refund')
        await db.commit()
        assert await _tickets(db, raffle.id, status='active') == 2
        fourth = await make_tx(db, 1, 100_000, external_id='d')
        assert [o.tickets_count for o in await accrual.accrue_transaction(db, fourth.id)] == [5]
        # Отмена возврата: в лимит влезает 0 из 5 — билеты остаются аннулированными.
        await annul.restore_for_transaction(db, first.id, reason='payment_refund')
        await db.commit()
        assert await _tickets(db, raffle.id, status='active') == 7
        assert await _tickets(db, raffle.id, status='annulled') == 5


async def test_max_tickets_validation(monkeypatch):
    async with raffle_db(monkeypatch) as db:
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


# --- №14: шифрование анкеты ------------------------------------------------------------


async def test_profile_is_stored_encrypted_and_read_decrypted(monkeypatch):
    async with raffle_db(monkeypatch) as db:
        member = user(1, username='ivan_petrov')
        db.add(member)
        await make_raffle(db, profile_mode='before_draw')
        await profile.save_profile(
            db, member, {'last_name': 'Иванов', 'phone': '8 999 123-45-67'}, pd_consent=True, source='test'
        )
        await db.commit()
        row = await db.get(RaffleParticipantProfile, 1)
        assert row.last_name.startswith('enc1:') and row.phone.startswith('enc1:')
        assert 'Иванов' not in row.last_name and row.pii_key_id == pii.current_key_id()
        shown = pii.view(row)
        assert (shown.last_name, shown.phone, shown.telegram_username) == ('Иванов', '+79991234567', 'ivan_petrov')
        # Частичное обновление не теряет зашифрованные поля.
        await profile.save_profile(db, member, {'first_name': 'Иван'}, pd_consent=False, source='test')
        shown = pii.view(await db.get(RaffleParticipantProfile, 1))
        assert (shown.last_name, shown.first_name) == ('Иванов', 'Иван')
        # Точный поиск по телефону и фамилии — по HMAC.
        for needle in ('+7 999 123 45 67', 'иванов'):
            found = await db.scalar(select(RaffleParticipantProfile.user_id).where(or_(*pii.search_conditions(needle))))
            assert found == 1


async def test_profile_without_key_is_refused(monkeypatch):
    async with raffle_db(monkeypatch) as db:
        member = user(1)
        db.add(member)
        await make_raffle(db, profile_mode='before_draw')
        monkeypatch.setattr(settings, 'RAFFLE_PII_ENCRYPTION_KEY', None)
        assert not pii.encryption_ready()
        with pytest.raises(pii.PiiKeyMissing):
            await profile.save_profile(db, member, {'last_name': 'Иванов'}, pd_consent=True, source='test')
        await db.rollback()
        assert await db.get(RaffleParticipantProfile, 1) is None


async def test_publishing_profile_raffle_requires_key(monkeypatch):
    async with raffle_db(monkeypatch) as db:
        raffle = await make_raffle(db, profile_mode='before_draw', published=False)
        monkeypatch.setattr(settings, 'RAFFLE_PII_ENCRYPTION_KEY', '')
        with pytest.raises(RaffleConflict) as error:
            await lifecycle.set_published(db, raffle.id, True)
        assert error.value.code == 'pii_encryption_key_missing'


async def test_reencrypt_plaintext_rows_is_idempotent_and_supports_rotation(monkeypatch):
    from cryptography.fernet import Fernet

    async with raffle_db(monkeypatch) as db:
        db.add(user(1))
        db.add(RaffleParticipantProfile(user_id=1, last_name='Петров', phone='+79990000001'))
        await db.commit()
        assert pii.view(await db.get(RaffleParticipantProfile, 1)).last_name == 'Петров'  # старая открытая
        assert await pii.reencrypt_profiles(db) == 1
        assert await pii.reencrypt_profiles(db) == 0
        row = await db.get(RaffleParticipantProfile, 1, populate_existing=True)
        assert row.last_name.startswith('enc1:') and row.phone_search_hash

        old_key = settings.RAFFLE_PII_ENCRYPTION_KEY
        monkeypatch.setattr(settings, 'RAFFLE_PII_ENCRYPTION_KEY', f'{Fernet.generate_key().decode()},{old_key}')
        assert await pii.reencrypt_profiles(db) == 1
        row = await db.get(RaffleParticipantProfile, 1, populate_existing=True)
        assert row.pii_key_id == pii.current_key_id()
        monkeypatch.setattr(settings, 'RAFFLE_PII_ENCRYPTION_KEY', settings.RAFFLE_PII_ENCRYPTION_KEY.split(',')[0])
        assert pii.view(row).last_name == 'Петров'


async def test_unknown_key_is_not_overwritten(monkeypatch):
    from cryptography.fernet import Fernet

    async with raffle_db(monkeypatch) as db:
        member = user(1)
        db.add(member)
        await make_raffle(db, profile_mode='before_draw')
        await profile.save_profile(db, member, {'last_name': 'Иванов'}, pd_consent=True, source='test')
        await db.commit()
        monkeypatch.setattr(settings, 'RAFFLE_PII_ENCRYPTION_KEY', Fernet.generate_key().decode())
        shown = pii.view(await db.get(RaffleParticipantProfile, 1))
        assert shown.unreadable and shown.last_name is None
        with pytest.raises(pii.PiiKeyMissing):
            await profile.save_profile(db, member, {'first_name': 'Иван'}, pd_consent=False, source='test')


# --- №12: текст согласия — юридическая страница -------------------------------------


async def test_consent_text_comes_from_legal_page(monkeypatch):
    async with raffle_db(monkeypatch) as db:
        member = user(1)
        db.add(member)
        await make_raffle(db, profile_mode='before_draw', pd_consent_text_i18n={'ru': '<p>старый текст</p>'})
        data = await views.profile_view(db, member, 'ru')
        assert data['pd_consent_text'] is None  # поле розыгрыша больше не используется
        await consent_page.upsert_page(db, 'ru', '<p>Согласие</p>', is_enabled=True)
        await consent_page.upsert_page(db, 'en', '<p>Consent</p>', is_enabled=False)
        await db.commit()
        data = await views.profile_view(db, member, 'en')  # en выключен → язык по умолчанию
        assert data['pd_consent_text'] == '<p>Согласие</p>'
        assert data['raffles_rules'][0]['pd_consent_text'] == '<p>Согласие</p>'
        assert data['storage_available'] is True


def test_gap_parsing_skips_garbage():
    gap = [[(START).isoformat(), (END).isoformat()], ['bad'], None]
    assert in_accrual_gap(gap, START + timedelta(hours=1))
    assert not in_accrual_gap(gap, END)
    assert not in_accrual_gap(None, START)


async def test_transaction_rows_unchanged_by_accrual(monkeypatch):
    """Билеты — не деньги: начисление не трогает строку платежа."""
    async with raffle_db(monkeypatch) as db:
        db.add(user(1))
        await make_raffle(db, max_tickets_per_user=1)
        tx = await make_tx(db, 1, 100_000)
        await accrual.accrue_transaction(db, tx.id)
        row = await db.get(Transaction, tx.id, populate_existing=True)
        assert (row.amount_kopeks, row.is_completed) == (100_000, True)
