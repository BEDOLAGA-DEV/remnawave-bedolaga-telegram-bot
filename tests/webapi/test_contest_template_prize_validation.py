"""``PATCH /contests/daily/templates/{id}`` stores only a prize the contest can pay out.

The stored ``prize_type`` / ``prize_value`` pair is checked with the same rules
as the bot editor, also when the request changes only one of the two.
``balance`` is in kopeks.
"""

from __future__ import annotations

import pytest
from fastapi import HTTPException
from sqlalchemy import select

from app.database.models import ContestTemplate
from app.webapi.routes import contests as contests_api
from app.webapi.schemas.contests import ContestTemplateUpdateRequest
from tests.fixtures.sqlite_memory import memory_session


TABLES = [ContestTemplate.__table__]


async def _seed(db, prize_type: str, prize_value: str) -> None:
    db.add(
        ContestTemplate(
            id=1,
            slug='lock_hack',
            name='Locks',
            prize_type=prize_type,
            prize_value=prize_value,
            max_winners=1,
            is_enabled=True,
            payload={},
        )
    )
    await db.commit()


async def _patch(db, **fields):
    return await contests_api.update_daily_template(
        template_id=1,
        payload=ContestTemplateUpdateRequest(**fields),
        _=None,
        db=db,
    )


async def _stored(db) -> tuple[str, str, str]:
    template = await db.scalar(
        select(ContestTemplate).where(ContestTemplate.id == 1).execution_options(populate_existing=True)
    )
    return template.prize_type, template.prize_value, template.name


@pytest.mark.parametrize(
    ('stored', 'change', 'detail'),
    [
        (('days', '3'), {'prize_type': 'traffic'}, 'prize_type must be one of: days, balance, custom'),
        (('days', '3'), {'prize_value': '3651'}, 'prize_value does not fit prize_type days: days is a whole number'),
        (('days', '3'), {'prize_value': '²'}, 'prize_value does not fit prize_type days'),
        (('days', '3'), {'prize_value': '-5'}, 'prize_value does not fit prize_type days'),
        (
            ('balance', '500'),
            {'prize_value': '1.5'},
            'prize_value does not fit prize_type balance: balance is an amount in kopeks',
        ),
        (('balance', '500'), {'prize_value': ''}, 'prize_value does not fit prize_type balance'),
        (
            ('balance', '50000'),
            {'prize_type': 'days', 'prize_value': '50000'},
            'prize_value does not fit prize_type days',
        ),
        (
            ('custom', 'Sticker pack'),
            {'prize_type': 'balance', 'prize_value': 'Hoodie'},
            'prize_value does not fit prize_type balance',
        ),
        # A new type alone would reinterpret the stored number in other units:
        # 3000 kopeks (30 RUB) would become 3000 days.
        (('balance', '3000'), {'prize_type': 'days'}, 'send prize_value together with a new prize_type: days is'),
        (('days', '30'), {'prize_type': 'balance'}, 'send prize_value together with a new prize_type: balance is'),
        (('days', '3'), {'prize_type': 'custom'}, 'send prize_value together with a new prize_type: custom is'),
        (
            ('days', '3'),
            {'prize_type': 'custom', 'prize_value': 'x' * 51},
            'prize_value does not fit prize_type custom',
        ),
    ],
)
async def test_patch_rejects_prize_the_contest_cannot_pay(
    monkeypatch, stored: tuple[str, str], change: dict, detail: str
) -> None:
    async with memory_session(monkeypatch, TABLES) as db:
        await _seed(db, *stored)

        with pytest.raises(HTTPException) as error:
            await _patch(db, **change, name='Renamed')

        assert error.value.status_code == 400
        assert error.value.detail.startswith(detail)
        assert await _stored(db) == (*stored, 'Locks'), 'nothing from the request is saved'


@pytest.mark.parametrize(
    ('stored', 'change', 'saved'),
    [
        (('days', '3'), {'prize_value': ' 30 '}, ('days', '30')),
        (('balance', '500'), {'prize_value': '50000'}, ('balance', '50000')),
        (('balance', '50000'), {'prize_type': 'days', 'prize_value': '7'}, ('days', '7')),
        (('days', '3'), {'prize_type': 'custom', 'prize_value': 'Hoodie'}, ('custom', 'Hoodie')),
        (('days', '3'), {'prize_type': 'days'}, ('days', '3')),
        (('custom', 'Sticker pack'), {'prize_value': 'Hoodie'}, ('custom', 'Hoodie')),
    ],
)
async def test_patch_saves_valid_prize_pair(
    monkeypatch, stored: tuple[str, str], change: dict, saved: tuple[str, str]
) -> None:
    async with memory_session(monkeypatch, TABLES) as db:
        await _seed(db, *stored)

        response = await _patch(db, **change)

        assert (response.prize_type, response.prize_value) == saved
        assert await _stored(db) == (*saved, 'Locks')


async def test_patch_without_prize_fields_does_not_check_the_stored_prize(monkeypatch) -> None:
    async with memory_session(monkeypatch, TABLES) as db:
        await _seed(db, 'days', 'abc')

        response = await _patch(db, name='Renamed')

        assert response.name == 'Renamed'
        assert await _stored(db) == ('days', 'abc', 'Renamed')
