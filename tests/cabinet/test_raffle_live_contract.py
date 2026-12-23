"""Эфирная панель не отдаёт ПДн и внутренние id — ни в данных, ни в схеме ответа.

Обходятся JSON ответов /live, /live/lookup (каждый вариант result) и
/live/winners, а также их JSON-схемы.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import HTTPException
from sqlalchemy import update

from app.cabinet.routes import admin_raffles as routes
from app.cabinet.schemas.raffles import (
    LiveFixWinnerRequest,
    LiveLookupRequest,
    LiveLookupResponse,
    LiveStateResponse,
    LiveWinnerResponse,
)
from app.database.models import RaffleDrawEntry
from app.services.raffle import annul, freeze
from tests.cabinet._raffle_fixtures import TABLES, add_user, make_raffle, make_request, pay
from tests.fixtures.sqlite_memory import memory_session


FORBIDDEN_KEYS = {
    'user_id',
    'telegram_id',
    'username',
    'telegram_username',
    'first_name',
    'last_name',
    'middle_name',
    'full_name',
    'name',
    'phone',
    'email',
    'whatsapp',
    'amount_kopeks',
    'amount',
    'payment_method',
    'award',
    'award_id',
    'ticket_id',
    'tickets_count',
    'profile',
    'contact_links',
    'profile_url',
    'source_key',
    'transaction_id',
}


def _walk_keys(value: Any) -> set[str]:
    keys: set[str] = set()
    if isinstance(value, dict):
        for key, item in value.items():
            keys.add(key)
            keys |= _walk_keys(item)
    elif isinstance(value, list):
        for item in value:
            keys |= _walk_keys(item)
    return keys


def _schema_property_names(schema: dict[str, Any]) -> set[str]:
    names: set[str] = set()
    for definition in [schema, *schema.get('$defs', {}).values()]:
        names |= set(definition.get('properties', {}))
    return names


@pytest.mark.parametrize('model', [LiveStateResponse, LiveLookupResponse, LiveWinnerResponse])
def test_live_response_schemas_have_no_pii_fields(model):
    assert not (_schema_property_names(model.model_json_schema()) & FORBIDDEN_KEYS)
    assert model.model_config.get('extra') == 'forbid'


ADMIN = SimpleNamespace(id=1, language='ru')


async def _lookup(db, raffle_id: int, text: str) -> dict:
    response = await routes.live_lookup(raffle_id, LiveLookupRequest(input=text), make_request(), admin=ADMIN, db=db)
    return response.model_dump(mode='json')


@pytest.mark.asyncio
async def test_live_payloads_never_carry_pii(monkeypatch):
    async with memory_session(monkeypatch, TABLES) as db:
        await add_user(db, 1)
        for uid in (2, 3, 4, 5):
            await add_user(db, uid, email=f'u{uid}@example.com')
        raffle = await make_raffle(db, admin_id=1)
        await pay(db, raffle, 2, 100000)  # 5 билетов, номера 1..5
        await pay(db, raffle, 3, 50000)  # номер 6
        refunded = await pay(db, raffle, 4, 50000)  # номер 7 — аннулируется
        await pay(db, raffle, 5, 50000)  # номер 8 — владелец «удалён»
        await freeze.freeze_raffle(db, raffle.id, actor_user_id=1)
        await db.commit()

        from app.database.models import RafflePaymentAward

        award = await db.get(RafflePaymentAward, refunded.award_id)
        await annul.annul_awards(db, [award], reason='payment_refund')
        await db.execute(
            update(RaffleDrawEntry)
            .where(RaffleDrawEntry.raffle_id == raffle.id, RaffleDrawEntry.live_number == 8)
            .values(user_id=None, ticket_id=None)
        )
        await db.commit()

        payloads: list[dict] = []
        results: dict[str, dict] = {}

        state = await routes.live_state(raffle.id, admin=ADMIN, db=db)
        payloads.append(state.model_dump(mode='json'))
        assert state.total_entries == 8
        assert state.excluded_numbers == [7]

        found = await _lookup(db, raffle.id, ' 0001 ')
        results['found'] = found
        assert found['card']['live_number'] == 1 and found['card']['public_code']

        prize_id = state.prizes[0].id
        winner = await routes.live_fix_winner(
            raffle.id,
            LiveFixWinnerRequest(lookup_id=found['lookup_id'], prize_id=prize_id),
            make_request(),
            admin=ADMIN,
            db=db,
        )
        payloads.append(winner.model_dump(mode='json'))
        assert winner.slot_no == 1 and winner.live_number == 1

        results['ticket_already_won'] = await _lookup(db, raffle.id, '1')
        results['owner_already_won'] = await _lookup(db, raffle.id, '2')
        results['out_of_range'] = await _lookup(db, raffle.id, '999')
        results['not_a_number'] = await _lookup(db, raffle.id, 'abc')
        results['excluded'] = await _lookup(db, raffle.id, '7')
        results['owner_deleted'] = await _lookup(db, raffle.id, '8')

        # Повторная фиксация того же владельца отклоняется сервером (one_prize_per_user).
        with pytest.raises(HTTPException) as error:
            await routes.live_fix_winner(
                raffle.id,
                LiveFixWinnerRequest(lookup_id=results['owner_already_won']['lookup_id'], prize_id=prize_id),
                make_request(),
                admin=ADMIN,
                db=db,
            )
        assert error.value.status_code == 409
        assert error.value.detail['code'] == 'owner_already_won'

        other = await make_raffle(db, admin_id=1, ended=False)
        results['not_frozen'] = await _lookup(db, other.id, '1')

        payloads.append(state.model_dump(mode='json'))
        payloads.append((await routes.live_state(raffle.id, admin=ADMIN, db=db)).model_dump(mode='json'))

        for result, payload in results.items():
            assert payload['result'] == result
            if result != 'found':
                assert payload['card'] is None
            payloads.append(payload)

        for payload in payloads:
            leaked = _walk_keys(payload) & FORBIDDEN_KEYS
            assert not leaked, f'эфир отдал запрещённые поля: {leaked}'
