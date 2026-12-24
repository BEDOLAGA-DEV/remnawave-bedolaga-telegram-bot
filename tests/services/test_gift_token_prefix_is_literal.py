"""Код подарка сравнивается с токеном буквально, а не как LIKE-шаблон.

Алфавит кода допускает `_`, а в LIKE это «любой символ»: без экранирования
код из одних подчёркиваний совпадал бы с чужим оплаченным подарком.
"""

from __future__ import annotations

import sqlite3
from typing import Any

import pytest
from sqlalchemy.dialects import sqlite as sqlite_dialect

from app.services.gift_claim_service import GiftClaimNotFoundError, claim_gift_for_user
from app.services.guest_purchase_service import get_claimable_gift


# Реальный формат токена (token_urlsafe(48) -> 64 символа), первый символ не '_'.
VICTIM_TOKEN = 'Vq3kP0aZ9xLm2N8bR7tY1uW4eS6dF5gH-jK0lQ2wE3rT4yU5iO6pA7sD8fG9hJ0k'
assert len(VICTIM_TOKEN) == 64


class _EmptyScalars:
    def first(self) -> None:
        return None


class _EmptyResult:
    def scalars(self) -> _EmptyScalars:
        return _EmptyScalars()


class _CapturingSession:
    """Запоминает SELECT, который сервис отправил бы в БД; строк не отдаёт."""

    def __init__(self) -> None:
        self.statements: list[Any] = []

    async def execute(self, statement: Any, *args: Any, **kwargs: Any) -> _EmptyResult:
        self.statements.append(statement)
        return _EmptyResult()

    async def flush(self) -> None:  # pragma: no cover - не достигается
        return None


def _statement_matches_victim(statement: Any) -> bool:
    """Выполнить WHERE сервиса на настоящем SQLite против строки с чужим токеном."""
    where_sql = str(
        statement.whereclause.compile(
            dialect=sqlite_dialect.dialect(),
            compile_kwargs={'literal_binds': True},
        )
    )
    conn = sqlite3.connect(':memory:')
    try:
        conn.execute(
            'CREATE TABLE guest_purchases (token TEXT, is_gift BOOLEAN, status TEXT, '
            'amount_kopeks INTEGER DEFAULT 100, refunded_kopeks INTEGER DEFAULT 0)'
        )
        conn.execute(
            'INSERT INTO guest_purchases (token, is_gift, status) VALUES (?, 1, ?)',
            (VICTIM_TOKEN, 'paid'),
        )
        rows = conn.execute(f'SELECT token FROM guest_purchases WHERE {where_sql}').fetchall()
    finally:
        conn.close()
    return any(row[0] == VICTIM_TOKEN for row in rows)


async def _claim_and_capture(claim_input: str, *, allow_legacy_short: bool) -> _CapturingSession:
    session = _CapturingSession()
    with pytest.raises(GiftClaimNotFoundError):
        await claim_gift_for_user(
            session,  # type: ignore[arg-type]
            claimant_user_id=424242,
            claim_input=claim_input,
            allow_legacy_short=allow_legacy_short,
        )
    return session


async def test_cabinet_code_of_underscores_must_not_match_foreign_gift() -> None:
    # POST /cabinet/gift/activate -> claim_gift_for_user(..., allow_legacy_short=True)
    session = await _claim_and_capture('________', allow_legacy_short=True)
    assert not any(_statement_matches_victim(s) for s in session.statements), (
        "код '________' находит чужой подарок: LIKE без ESCAPE трактует '_' как любой символ"
    )


async def test_bot_gift_code_of_underscores_must_not_match_foreign_gift() -> None:
    # Бот: текст кода подарка / deep link -> claim_gift_for_user(..., allow_legacy_short=False)
    session = await _claim_and_capture('GIFT_' + '_' * 48, allow_legacy_short=False)
    assert not any(_statement_matches_victim(s) for s in session.statements), (
        "код 'GIFT_' + 48x'_' находит чужой подарок через бот"
    )


async def test_invite_gift_lookup_of_underscores_must_not_match_foreign_gift() -> None:
    # /start GIFT_<59 '_'> -> RegistrationInviteService.validate -> get_claimable_gift
    session = _CapturingSession()
    gift = await get_claimable_gift(session, '_' * 59, for_update=False)  # type: ignore[arg-type]
    assert gift is None
    assert not any(_statement_matches_victim(s) for s in session.statements), (
        "get_claimable_gift('_'*59) находит чужой оплаченный подарок (обход invite-only и кража подарка)"
    )
