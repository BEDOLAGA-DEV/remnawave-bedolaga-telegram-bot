"""Admin editor of daily contest templates: prize units and prize checks.

``balance`` prizes are stored in kopeks: the editor says so and shows the
amount in currency next to the raw value. A ``prize_type`` / ``prize_value``
pair the contest could not pay out is not saved, also when only one of the two
is edited.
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
        (
            ('balance', '50000'),
            'prize_type',
            'days',
            f'Значение приза «50000» не подходит для типа days. Сначала задайте значение, затем смените тип. {DAYS_RULE}',
        ),
        (
            ('custom', '<VIP>'),
            'prize_type',
            'balance',
            (
                'Значение приза «&lt;VIP&gt;» не подходит для типа balance. '
                f'Сначала задайте значение, затем смените тип. {BALANCE_RULE}'
            ),
        ),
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
        (('days', '3'), 'prize_type', 'balance', ('balance', '3'), f'3 = {settings.format_price(3)}'),
        (('custom', '7'), 'prize_type', 'days', ('days', '7'), '7'),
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
