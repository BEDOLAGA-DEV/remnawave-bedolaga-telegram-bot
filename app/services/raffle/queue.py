"""Очередь уведомлений розыгрыша: правила по умолчанию и постановка в очередь.

Постановка — это строка ``raffle_notification_log`` со статусом ``queued`` и
уникальным ``dedupe_key``; она пишется в той же транзакции, что и событие
(начисление, заморозка, аннулирование). Отправка — только после commit, циклом
``RaffleService`` (диспетчер в ``notifications.py``).
"""

from __future__ import annotations

from datetime import UTC, datetime, time

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database.models import RaffleNotificationLog, RaffleNotificationRule

from .constants import (
    CHANNEL_EMAIL,
    CHANNEL_TELEGRAM,
    NOTIFY_EVENTS,
    NOTIFY_NUMBERS_ASSIGNED,
    NOTIFY_PROFILE_MISSING,
    NOTIFY_REMINDER,
    NOTIFY_TICKET_ANNULLED,
    NOTIFY_TICKETS_ACCRUED,
    NOTIFY_WINNER,
    REMINDER_OFFSETS,
)
from .db import insert_ignore


DEFAULT_REMINDER_TIME = time(12, 0)


def default_rules(raffle_id: int) -> list[RaffleNotificationRule]:
    """Набор правил нового розыгрыша (§8.1). Победителю — выключено (решение №9)."""
    rules = [
        RaffleNotificationRule(raffle_id=raffle_id, event_key=NOTIFY_TICKETS_ACCRUED, offset_days=0),
        RaffleNotificationRule(raffle_id=raffle_id, event_key=NOTIFY_PROFILE_MISSING, offset_days=0),
        RaffleNotificationRule(raffle_id=raffle_id, event_key=NOTIFY_NUMBERS_ASSIGNED, offset_days=0),
        RaffleNotificationRule(raffle_id=raffle_id, event_key=NOTIFY_WINNER, offset_days=0, enabled=False),
        RaffleNotificationRule(raffle_id=raffle_id, event_key=NOTIFY_TICKET_ANNULLED, offset_days=0),
    ]
    rules.extend(
        RaffleNotificationRule(
            raffle_id=raffle_id, event_key=NOTIFY_REMINDER, offset_days=offset, send_time=DEFAULT_REMINDER_TIME
        )
        for offset in REMINDER_OFFSETS
    )
    for rule in rules:
        rule.enabled = True if rule.enabled is None else rule.enabled
        rule.channel_telegram = True
        rule.channel_email = True
    return rules


async def get_rule(
    db: AsyncSession, raffle_id: int, event_key: str, offset_days: int = 0
) -> RaffleNotificationRule | None:
    if event_key not in NOTIFY_EVENTS:
        return None
    return await db.scalar(
        select(RaffleNotificationRule).where(
            RaffleNotificationRule.raffle_id == raffle_id,
            RaffleNotificationRule.event_key == event_key,
            RaffleNotificationRule.offset_days == offset_days,
        )
    )


def _channels(rule: RaffleNotificationRule) -> list[str]:
    channels = []
    if rule.channel_telegram:
        channels.append(CHANNEL_TELEGRAM)
    if rule.channel_email:
        channels.append(CHANNEL_EMAIL)
    return channels


def dedupe_key(raffle_id: int, tag: str, user_id: int, channel: str) -> str:
    short = 'tg' if channel == CHANNEL_TELEGRAM else 'em'
    return f'r{raffle_id}:{tag}:u{user_id}:{short}'[:160]


async def enqueue(
    db: AsyncSession,
    raffle_id: int,
    user_id: int,
    event_key: str,
    tag: str,
    *,
    offset_days: int = 0,
    rule: RaffleNotificationRule | None = None,
) -> int:
    """Ставит уведомление в очередь по включённым каналам правила. Возвращает число новых строк.

    ``tag`` делает ключ уникальным для события (например, ``acc:b{minute}`` или
    ``rem5``): повторная постановка с тем же ключом ничего не делает.
    """
    if rule is None:
        rule = await get_rule(db, raffle_id, event_key, offset_days)
    if rule is None or not rule.enabled:
        return 0
    inserted = 0
    now = datetime.now(UTC)
    for channel in _channels(rule):
        row_id = await insert_ignore(
            db,
            RaffleNotificationLog.__table__,
            {
                'raffle_id': raffle_id,
                'rule_id': rule.id,
                'user_id': user_id,
                'event_key': event_key,
                'channel': channel,
                'dedupe_key': dedupe_key(raffle_id, tag, user_id, channel),
                'status': 'queued',
                'attempts': 0,
                'created_at': now,
            },
            conflict_columns=['dedupe_key'],
        )
        if row_id is not None:
            inserted += 1
    return inserted


def accrual_tag(now: datetime | None = None) -> str:
    """Склейка начислений: один ключ на пользователя в минутном окне."""
    moment = now or datetime.now(UTC)
    return f'acc:b{int(moment.timestamp()) // 60}'
