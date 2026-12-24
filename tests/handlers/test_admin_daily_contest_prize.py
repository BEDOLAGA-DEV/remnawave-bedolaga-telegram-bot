"""Admin editor of daily contest templates: prize units and prize checks.

``balance`` prizes are stored in kopeks: the editor says so and shows the
amount in currency next to the raw value. A ``prize_type`` / ``prize_value``
pair the contest could not pay out is not saved, also when only one of the two
is edited. A new type is saved only together with a value entered for it.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from app.config import settings
from app.database.models import ContestTemplate
from app.handlers.admin import daily_contests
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


def _admin_handler(name: str):
    handler = getattr(daily_contests, name)
    while hasattr(handler, '__wrapped__'):
        handler = handler.__wrapped__
    return handler


async def _template_prize(db) -> tuple[str, str]:
    template = await db.scalar(
        select(ContestTemplate).where(ContestTemplate.id == 1).execution_options(populate_existing=True)
    )
    return template.prize_type, template.prize_value


async def _edit_template(db, field: str, value: str) -> str:
    state = AsyncMock()
    state.get_data.return_value = {'template_id': 1, 'field': field}
    message = SimpleNamespace(text=value, answer=AsyncMock())
    await _admin_handler('process_edit_field')(message, state, SimpleNamespace(id=1, language='ru'), db)
    state.clear.assert_awaited_once()
    return message.answer.await_args.args[0]


DAYS_RULE = 'days — число дней, целое от 1 до 3650.'
BALANCE_RULE = (
    f'balance — сумма в копейках, целое от 1 до 2147483647. Например, 50000 = {settings.format_price(50000)}.'
)


@pytest.mark.parametrize(
    ('stored', 'field', 'value', 'reply'),
    [
        (('days', '3'), 'prize_value', '²', f'Недопустимое значение приза. {DAYS_RULE}'),
        (('days', '3'), 'prize_value', '3651', f'Недопустимое значение приза. {DAYS_RULE}'),
        (('balance', '50000'), 'prize_value', '1.5', f'Недопустимое значение приза. {BALANCE_RULE}'),
        (('days', '3'), 'prize_type', 'traffic', 'Тип приза: days, balance или custom.'),
    ],
)
async def test_admin_editor_rejects_unusable_prize(
    monkeypatch, stored: tuple[str, str], field: str, value: str, reply: str
) -> None:
    async with memory_session(monkeypatch, TABLES) as db:
        await _seed(db, *stored)

        assert await _edit_template(db, field, value) == reply
        assert await _template_prize(db) == stored


@pytest.mark.parametrize(
    ('stored', 'field', 'value', 'saved', 'shown'),
    [
        (('balance', '500'), 'prize_value', ' 50000 ', ('balance', '50000'), f'50000 = {settings.format_price(50000)}'),
        (('balance', '1550'), 'prize_value', '50050', ('balance', '50050'), '50050 = 500.5 ₽'),
        (('days', '3'), 'prize_type', 'days', ('days', '3'), '3'),
    ],
)
async def test_admin_editor_saves_prize_and_shows_it_in_currency(
    monkeypatch, stored: tuple[str, str], field: str, value: str, saved: tuple[str, str], shown: str
) -> None:
    async with memory_session(monkeypatch, TABLES) as db:
        await _seed(db, *stored)

        reply = await _edit_template(db, field, value)

        assert await _template_prize(db) == saved
        assert reply.endswith(f'Тип приза: {saved[0]} | Значение: {shown}')


async def test_admin_card_and_prompt_explain_balance_units(monkeypatch) -> None:
    async with memory_session(monkeypatch, TABLES) as db:
        await _seed(db, 'balance', '50000')
        db_user = SimpleNamespace(id=1, language='ru')

        card = SimpleNamespace(
            data='admin_daily_contest_1', message=SimpleNamespace(edit_text=AsyncMock()), answer=AsyncMock()
        )
        await _admin_handler('show_daily_contest')(card, db_user, db)
        assert (
            f'Тип приза: balance | Значение: 50000 = {settings.format_price(50000)}'
            in (card.message.edit_text.await_args.args[0])
        )

        prompt = SimpleNamespace(
            data='admin_daily_edit_1_prize_value', message=SimpleNamespace(edit_text=AsyncMock()), answer=AsyncMock()
        )
        await _admin_handler('prompt_edit_field')(prompt, db_user, db, AsyncMock())
        text = prompt.message.edit_text.await_args.args[0]
        assert 'balance — копейки' in text
        assert text.endswith(BALANCE_RULE)


class _FakeState:
    """FSM state kept in a dict, as the handlers see it between messages."""

    def __init__(self, data: dict) -> None:
        self.data = dict(data)
        self.cleared = False

    async def get_data(self) -> dict:
        return dict(self.data)

    async def update_data(self, **values) -> None:
        self.data.update(values)

    async def clear(self) -> None:
        self.data.clear()
        self.cleared = True


async def _send(db, state: _FakeState, value: str) -> str:
    message = SimpleNamespace(text=value, answer=AsyncMock())
    await _admin_handler('process_edit_field')(message, state, SimpleNamespace(id=1, language='ru'), db)
    return message.answer.await_args.args[0]


@pytest.mark.parametrize(
    ('stored', 'new_type', 'value', 'saved', 'shown', 'rule'),
    [
        # 3000 kopeks (30 RUB) must not silently become 3000 days.
        (('balance', '3000'), 'days', '7', ('days', '7'), '7', DAYS_RULE),
        (('days', '30'), 'balance', '50050', ('balance', '50050'), '50050 = 500.5 ₽', BALANCE_RULE),
        (('custom', '<VIP>'), 'balance', '500', ('balance', '500'), '500 = 5 ₽', BALANCE_RULE),
    ],
)
async def test_admin_editor_saves_new_prize_type_only_with_its_value(
    monkeypatch, stored, new_type, value, saved, shown, rule
) -> None:
    async with memory_session(monkeypatch, TABLES) as db:
        await _seed(db, *stored)
        state = _FakeState({'template_id': 1, 'field': 'prize_type'})

        prompt = await _send(db, state, new_type)

        assert prompt == f'Тип приза станет {new_type}. Введите значение приза для этого типа. {rule}'
        assert await _template_prize(db) == stored, 'the type alone is not saved'
        assert not state.cleared
        assert state.data['field'] == 'prize_value'

        reply = await _send(db, state, value)

        assert await _template_prize(db) == saved
        assert reply.endswith(f'Тип приза: {saved[0]} | Значение: {shown}')
        assert state.cleared


async def test_admin_editor_keeps_old_prize_when_value_for_new_type_is_invalid(monkeypatch) -> None:
    async with memory_session(monkeypatch, TABLES) as db:
        await _seed(db, 'balance', '3000')
        state = _FakeState({'template_id': 1, 'field': 'prize_type'})

        await _send(db, state, 'days')
        reply = await _send(db, state, '3651')

        assert reply == f'Недопустимое значение приза. {DAYS_RULE}'
        assert await _template_prize(db) == ('balance', '3000')
        assert state.cleared


async def test_admin_prompt_drops_a_new_type_left_from_an_abandoned_edit(monkeypatch) -> None:
    async with memory_session(monkeypatch, TABLES) as db:
        await _seed(db, 'balance', '3000')
        state = _FakeState({'template_id': 1, 'field': 'prize_type'})
        await _send(db, state, 'days')

        prompt = SimpleNamespace(
            data='admin_daily_edit_1_prize_value', message=SimpleNamespace(edit_text=AsyncMock()), answer=AsyncMock()
        )
        state.set_state = AsyncMock()
        await _admin_handler('prompt_edit_field')(prompt, SimpleNamespace(id=1, language='ru'), db, state)
        await _send(db, state, '5000')

        assert await _template_prize(db) == ('balance', '5000')


def test_admin_prize_display_shows_exact_kopeks(monkeypatch) -> None:
    monkeypatch.setattr(settings, 'PRICE_ROUNDING_ENABLED', True)

    assert daily_contests._prize_value_display('balance', '50050') == '50050 = 500.5 ₽'
    assert daily_contests._prize_value_display('balance', '1550') == '1550 = 15.5 ₽'
    assert daily_contests._prize_value_display('balance', '50') == '50 = 0.5 ₽'
