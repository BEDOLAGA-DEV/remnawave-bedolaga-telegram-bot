"""Общие заготовки для тестов API розыгрышей (SQLite в памяти)."""

from __future__ import annotations

import inspect
from datetime import UTC, datetime, timedelta
from itertools import count

from starlette.requests import Request

from app.database.models import Base, User
from app.services.raffle import lifecycle
from app.services.raffle.accrual import accrue_facts
from app.services.raffle.classifier import PaymentFacts
from app.services.raffle.constants import SOURCE_TRANSACTION


TABLES = list(Base.metadata.sorted_tables)
_keys = count(1)


def make_request(method: str = 'POST', path: str = '/cabinet/admin/raffles') -> Request:
    return Request(
        {
            'type': 'http',
            'method': method,
            'path': path,
            'headers': [(b'user-agent', b'pytest')],
            'client': ('127.0.0.1', 5000),
            'query_string': b'',
            'server': ('test', 80),
            'scheme': 'http',
        }
    )


def required_permissions(endpoint, parameter: str = 'admin') -> set[str]:
    dependency = inspect.signature(endpoint).parameters[parameter].default.dependency
    return set(inspect.getclosurevars(dependency).nonlocals['permissions'])


async def add_user(db, user_id: int, **kw) -> User:
    user = User(
        id=user_id,
        telegram_id=1000 + user_id,
        username=kw.pop('username', f'user{user_id}name'),
        first_name=kw.pop('first_name', 'Имя'),
        language='ru',
        status='active',
        balance_kopeks=0,
        **kw,
    )
    db.add(user)
    await db.flush()
    return user


async def make_raffle(db, admin_id: int, *, ended: bool = True, profile_mode: str = 'none', **extra):
    now = datetime.now(UTC)
    if ended:
        starts, ends, draw = now - timedelta(days=10), now - timedelta(days=1), now + timedelta(hours=1)
    else:
        starts, ends, draw = now - timedelta(days=1), now + timedelta(days=5), now + timedelta(days=6)
    raffle = await lifecycle.create_raffle(
        db,
        {
            'title_i18n': {'ru': 'Розыгрыш', 'en': 'Raffle'},
            'accrual_starts_at': starts,
            'accrual_ends_at': ends,
            'draw_at': draw,
            'timezone': 'UTC',
            'profile_mode': profile_mode,
            **extra,
        },
        actor_user_id=admin_id,
    )
    await lifecycle.replace_thresholds(
        db, raffle.id, [{'min_amount_kopeks': 50000, 'tickets': 1}, {'min_amount_kopeks': 100000, 'tickets': 5}]
    )
    await lifecycle.replace_prizes(
        db, raffle.id, [{'title_i18n': {'ru': 'Приз'}, 'quantity': 2}, {'title_i18n': {'ru': 'Второй'}, 'quantity': 1}]
    )
    await lifecycle.activate(db, raffle.id)
    await lifecycle.set_published(db, raffle.id, True)
    await db.commit()
    return raffle


async def pay(db, raffle, user_id: int, amount_kopeks: int):
    paid_at = raffle.accrual_starts_at + timedelta(hours=1)
    facts = PaymentFacts(
        source_kind=SOURCE_TRANSACTION,
        source_key=f'tx:test:{next(_keys)}',
        user_id=user_id,
        amount_kopeks=amount_kopeks,
        paid_at=paid_at,
        payment_method='yookassa',
    )
    outcome = await accrue_facts(db, raffle.id, facts)
    await db.commit()
    return outcome
