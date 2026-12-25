"""POST /users/{user_id}/deposit: кого пополнять — без угадывания.

user_id принимался как Telegram ID либо внутренний ID, и сначала искался
Telegram ID. Если число совпадало с Telegram ID одного пользователя и
внутренним ID другого, деньги молча уходили первому. Теперь тип можно задать
явно (id_type), а в режиме auto такая неоднозначность даёт 409.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from app.config import settings
from app.webapi.routes import users as users_route
from app.webapi.schemas.users import BalanceDepositRequest


BY_TELEGRAM = SimpleNamespace(id=2, telegram_id=42)
BY_INTERNAL = SimpleNamespace(id=42, telegram_id=900000042)


@pytest.fixture
def credit(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    monkeypatch.setattr(settings, 'WEB_API_MANUAL_DEPOSIT_MAX_KOPEKS', 0)
    monkeypatch.setattr(users_route, '_open_bot', lambda: None)

    async def by_telegram(_db, value):
        return BY_TELEGRAM if value == 42 else None

    async def by_internal(_db, value):
        return BY_INTERNAL if value == 42 else None

    monkeypatch.setattr(users_route, 'get_user_by_telegram_id', by_telegram)
    monkeypatch.setattr(users_route, 'get_user_by_id', by_internal)
    mock = AsyncMock(
        return_value=SimpleNamespace(
            duplicate=False,
            transaction=SimpleNamespace(id=1, amount_kopeks=100),
            old_balance_kopeks=0,
            new_balance_kopeks=100,
        )
    )
    monkeypatch.setattr(users_route, 'credit_manual_topup', mock)
    return mock


async def _deposit(**kwargs):
    return await users_route.deposit_balance(
        user_id=42, payload=BalanceDepositRequest(amount_kopeks=100), token=None, db=SimpleNamespace(), **kwargs
    )


async def test_ambiguous_number_is_refused_in_auto_mode(credit: AsyncMock) -> None:
    with pytest.raises(HTTPException) as exc:
        await _deposit()

    assert exc.value.status_code == 409
    credit.assert_not_awaited()


@pytest.mark.parametrize(('id_type', 'expected'), [('id', BY_INTERNAL), ('telegram_id', BY_TELEGRAM)])
async def test_explicit_id_type_picks_that_user(credit: AsyncMock, id_type: str, expected) -> None:
    response = await _deposit(id_type=id_type)

    assert response.user_id == expected.id
    assert credit.await_args.args[1] is expected


async def test_unambiguous_auto_lookup_still_works(monkeypatch: pytest.MonkeyPatch, credit: AsyncMock) -> None:
    async def no_internal(_db, _value):
        return None

    monkeypatch.setattr(users_route, 'get_user_by_id', no_internal)

    response = await _deposit()

    assert response.user_id == BY_TELEGRAM.id
