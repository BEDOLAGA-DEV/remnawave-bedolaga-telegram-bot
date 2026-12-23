"""Журнал эфира и доступа к ПДн: append-only, строки сцеплены sha256.

``hash = sha256(prev_hash ‖ canonical_json(row))``. Цепочка ведётся отдельно для
каждого розыгрыша. Запись сериализуется транзакционной advisory-блокировкой
PostgreSQL по id розыгрыша — её берут последней, после строк розыгрыша, билетов
и побед, поэтому цикла ожидания с ними нет. В SQLite (тесты) писатель один.
UPDATE и DELETE журнала в сервисе нет.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.database.models import RaffleDrawEvent

from .codes import chain_hash


# Пространство имён advisory-блокировок модуля (произвольная константа).
_ADVISORY_NAMESPACE = 0x5246  # 'RF'

_HASHED_FIELDS = (
    'raffle_id',
    'actor_user_id',
    'action',
    'input_raw',
    'live_number',
    'result',
    'ticket_id',
    'winner_id',
    'prize_id',
    'details',
    'ip',
    'created_at',
)


def _row_payload(event: RaffleDrawEvent) -> dict[str, Any]:
    payload = {field: getattr(event, field) for field in _HASHED_FIELDS}
    created_at = payload['created_at']
    if isinstance(created_at, datetime) and created_at.tzinfo is None:
        payload['created_at'] = created_at.replace(tzinfo=UTC)
    return payload


async def _lock_chain(db: AsyncSession, raffle_id: int) -> None:
    if db.bind.dialect.name == 'postgresql':
        await db.execute(
            text('SELECT pg_advisory_xact_lock(:namespace, :raffle_id)'),
            {'namespace': _ADVISORY_NAMESPACE, 'raffle_id': raffle_id},
        )


async def append_event(
    db: AsyncSession,
    raffle_id: int,
    action: str,
    *,
    actor_user_id: int | None = None,
    input_raw: str | None = None,
    live_number: int | None = None,
    result: str | None = None,
    ticket_id: int | None = None,
    winner_id: int | None = None,
    prize_id: int | None = None,
    details: dict[str, Any] | None = None,
    ip: str | None = None,
) -> RaffleDrawEvent:
    """Добавляет событие в журнал (flush, без commit). ``details`` — без ПДн."""
    await _lock_chain(db, raffle_id)
    prev_hash = await db.scalar(
        select(RaffleDrawEvent.hash)
        .where(RaffleDrawEvent.raffle_id == raffle_id)
        .order_by(RaffleDrawEvent.id.desc())
        .limit(1)
    )
    # Микросекунды отбрасываются: так время одинаково хранится и читается
    # в PostgreSQL и SQLite, и пересчёт хэша не зависит от диалекта.
    created_at = datetime.now(UTC).replace(microsecond=0)
    event = RaffleDrawEvent(
        raffle_id=raffle_id,
        actor_user_id=actor_user_id,
        action=action,
        input_raw=(input_raw[:64] if input_raw is not None else None),
        live_number=live_number,
        result=result,
        ticket_id=ticket_id,
        winner_id=winner_id,
        prize_id=prize_id,
        details=details,
        ip=(ip[:64] if ip else None),
        created_at=created_at,
        prev_hash=prev_hash,
    )
    event.hash = chain_hash(prev_hash, _row_payload(event))
    db.add(event)
    await db.flush()
    return event


def verify_chain(events: list[RaffleDrawEvent]) -> bool:
    """Проверяет цепочку событий одного розыгрыша, упорядоченных по id."""
    prev_hash: str | None = None
    for event in events:
        if event.prev_hash != prev_hash:
            return False
        if chain_hash(prev_hash, _row_payload(event)) != event.hash:
            return False
        prev_hash = event.hash
    return True


async def chain_is_valid(db: AsyncSession, raffle_id: int) -> bool:
    events = list(
        (
            await db.execute(
                select(RaffleDrawEvent).where(RaffleDrawEvent.raffle_id == raffle_id).order_by(RaffleDrawEvent.id)
            )
        )
        .scalars()
        .all()
    )
    return verify_chain(events)
