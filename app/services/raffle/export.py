"""Выгрузка розыгрыша в CSV или XLSX (участники, билеты, начисления, победители).

Содержит ПДн — доступна только с правом ``raffle:pii``; сам факт выгрузки
журналируется вызывающим роутом. CSV: каждая строковая ячейка проходит
``sanitize_csv_cell`` (защита от формул). XLSX: ``openpyxl`` в write-only режиме,
строки — явный текст, апостроф только перед ``=`` (см. ``to_xlsx``).
"""

from __future__ import annotations

import csv
import io
from collections.abc import Iterable
from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database.models import (
    RaffleDrawEntry,
    RaffleParticipantProfile,
    RafflePaymentAward,
    RaffleTicket,
    User,
)
from app.utils.csv_safety import sanitize_csv_cell

from . import queries
from .errors import RaffleValidation


EXPORT_KINDS = ('participants', 'tickets', 'accruals', 'winners')
EXPORT_FORMATS = ('csv', 'xlsx')

_PROFILE_COLUMNS = (
    'last_name',
    'first_name',
    'middle_name',
    'phone',
    'telegram_username',
    'whatsapp',
    'preferred_contact',
)


def _cell(value: Any) -> Any:
    if value is None:
        return ''
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, bool):
        return 'yes' if value else 'no'
    if isinstance(value, str):
        return sanitize_csv_cell(value)
    if isinstance(value, dict | list):
        return sanitize_csv_cell(str(value))
    return value


def _xlsx_value(value: Any) -> Any:
    """Значение ячейки XLSX: даты — ISO, булевы — yes/no, словари — строкой; без CSV-экранирования."""
    if value is None:
        return ''
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, bool):
        return 'yes' if value else 'no'
    if isinstance(value, dict | list):
        return str(value)
    return value


def to_xlsx(header: list[str], rows: Iterable[list[Any]], *, sheet_title: str) -> bytes:
    """Книга XLSX с одним листом. Строки пишутся как текст (тип ``s``).

    В XLSX формулой становится только строка с ``=`` в начале, поэтому апостроф
    ставится лишь перед ``=``: телефон ``+7…`` остаётся как есть. Символы,
    запрещённые в XML, вырезаются.
    """
    from openpyxl import Workbook
    from openpyxl.cell import WriteOnlyCell
    from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE

    workbook = Workbook(write_only=True)
    sheet = workbook.create_sheet(title=sheet_title[:31])

    def row_cells(values: Iterable[Any]) -> list[Any]:
        cells: list[Any] = []
        for raw in values:
            value = _xlsx_value(raw)
            if isinstance(value, str):
                value = ILLEGAL_CHARACTERS_RE.sub('', value)
                if value.startswith('='):
                    value = f"'{value}"
                cell = WriteOnlyCell(sheet, value=value)
                cell.data_type = 's'
                cells.append(cell)
            else:
                cells.append(value)
        return cells

    sheet.append(row_cells(header))
    for row in rows:
        sheet.append(row_cells(row))
    output = io.BytesIO()
    workbook.save(output)
    return output.getvalue()


def to_csv(header: list[str], rows: Iterable[list[Any]]) -> str:
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(header)
    for row in rows:
        writer.writerow([_cell(value) for value in row])
    return output.getvalue()


async def _profiles(db: AsyncSession, user_ids: set[int]) -> dict[int, RaffleParticipantProfile]:
    if not user_ids:
        return {}
    rows = await db.execute(select(RaffleParticipantProfile).where(RaffleParticipantProfile.user_id.in_(user_ids)))
    return {p.user_id: p for p in rows.scalars().all()}


async def export_rows(db: AsyncSession, raffle_id: int, kind: str, *, lang: str) -> tuple[list[str], list[list[Any]]]:
    await queries.get_raffle(db, raffle_id)
    if kind == 'participants':
        rows: list[list[Any]] = []
        page = 1
        while True:
            chunk = await queries.participants(db, raffle_id, include_pii=True, page=page, limit=200)
            for item in chunk['items']:
                profile = item.get('profile') or {}
                rows.append(
                    [
                        item['user_id'],
                        item.get('username'),
                        item['tickets_total'],
                        *[item['tickets_by_status'].get(s, 0) for s in sorted(item['tickets_by_status'])],
                        item['awarded_amount_kopeks'],
                        item['has_profile'],
                        *[profile.get(c) for c in _PROFILE_COLUMNS],
                        profile.get('pd_consent_at'),
                    ]
                )
            if page * 200 >= chunk['total']:
                break
            page += 1
        from .constants import TICKET_STATUSES

        header = [
            'user_id',
            'username',
            'tickets_total',
            *[f'tickets_{s}' for s in sorted(TICKET_STATUSES)],
            'awarded_amount_kopeks',
            'has_profile',
            *_PROFILE_COLUMNS,
            'pd_consent_at',
        ]
        return header, rows

    if kind == 'tickets':
        result = await db.execute(
            select(RaffleTicket, RaffleDrawEntry.live_number, User.username)
            .outerjoin(
                RaffleDrawEntry,
                (RaffleDrawEntry.ticket_id == RaffleTicket.id) & (RaffleDrawEntry.raffle_id == RaffleTicket.raffle_id),
            )
            .outerjoin(User, User.id == RaffleTicket.user_id)
            .where(RaffleTicket.raffle_id == raffle_id)
            .order_by(RaffleTicket.issued_at, RaffleTicket.id)
        )
        header = ['public_code', 'live_number', 'user_id', 'username', 'status', 'issued_at', 'origin_raffle_id']
        return header, [
            [t.public_code, number, t.user_id, username, t.status, t.issued_at, t.origin_raffle_id]
            for t, number, username in result.all()
        ]

    if kind == 'accruals':
        awards = (
            (
                await db.execute(
                    select(RafflePaymentAward)
                    .where(RafflePaymentAward.raffle_id == raffle_id)
                    .order_by(RafflePaymentAward.id)
                )
            )
            .scalars()
            .all()
        )
        header = list(queries.award_payload(awards[0]).keys()) if awards else list(_AWARD_HEADER)
        return header, [list(queries.award_payload(a).values()) for a in awards]

    if kind == 'winners':
        data = await queries.winners(db, raffle_id, include_pii=True, lang=lang)
        header = [
            'winner_id',
            'prize_title',
            'slot_no',
            'live_number',
            'public_code',
            'user_id',
            'status',
            'revoked_reason',
            'handover_status',
            'handed_over_at',
            *_PROFILE_COLUMNS,
        ]
        rows = []
        for item in data['items']:
            profile = item.get('profile') or {}
            rows.append(
                [
                    item['id'],
                    item['prize_title'],
                    item['slot_no'],
                    item['live_number'],
                    item['public_code'],
                    item['user_id'],
                    item['status'],
                    item['revoked_reason'],
                    item['handover_status'],
                    item['handed_over_at'],
                    *[profile.get(c) for c in _PROFILE_COLUMNS],
                ]
            )
        return header, rows
    raise RaffleValidation('invalid_export_kind')


_AWARD_HEADER = (
    'id',
    'user_id',
    'source_kind',
    'source_key',
    'transaction_id',
    'guest_purchase_id',
    'payment_method',
    'amount_kopeks',
    'paid_at',
    'threshold_min_kopeks',
    'tickets_count',
    'status',
    'annulled_at',
    'annul_reason',
    'created_at',
)


EXPORT_MEDIA_TYPES = {
    'csv': 'text/csv',
    'xlsx': 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
}


async def export_file(db: AsyncSession, raffle_id: int, kind: str, *, fmt: str, lang: str) -> tuple[bytes | str, int]:
    """Содержимое файла (CSV-текст или байты XLSX) и число строк."""
    if kind not in EXPORT_KINDS:
        raise RaffleValidation('invalid_export_kind')
    if fmt not in EXPORT_FORMATS:
        raise RaffleValidation('invalid_export_format')
    header, rows = await export_rows(db, raffle_id, kind, lang=lang)
    if fmt == 'xlsx':
        return to_xlsx(header, rows, sheet_title=kind), len(rows)
    return to_csv(header, rows), len(rows)
