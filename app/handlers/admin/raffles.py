"""Админ-меню бота: «Розыгрыши» — сводка активных и запланированных и вход в админку кабинета.

Управление розыгрышами живёт в кабинете (``/admin/raffles``); бот показывает
только сводку (без ПДн) и кнопки WebApp. Доступ — админ бота и право RBAC
``raffle:read``.
"""

from __future__ import annotations

import html
from urllib.parse import urlsplit, urlunsplit

import structlog
from aiogram import Dispatcher, F, types
from aiogram.exceptions import TelegramBadRequest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.database.models import Raffle, User
from app.localization.texts import get_texts
from app.services.permission_service import PermissionService
from app.services.raffle.constants import (
    LIVE_TICKET_STATUSES,
    RAFFLE_ACTIVE,
    RAFFLE_DRAFT,
    RAFFLE_FROZEN,
    TICKET_WON,
)
from app.services.raffle.i18n import pick_text
from app.services.raffle.queries import participant_counts, ticket_status_counts
from app.utils.decorators import admin_required, error_handler
from app.utils.timezone import format_local_datetime


logger = structlog.get_logger(__name__)

CB_ADMIN_RAFFLES = 'admin_raffles'
MAX_LISTED = 10
MAX_WEBAPP_BUTTONS = 5
_STATUS_KEYS = {
    RAFFLE_DRAFT: 'ADMIN_RAFFLES_STATUS_DRAFT',
    RAFFLE_ACTIVE: 'ADMIN_RAFFLES_STATUS_ACTIVE',
    RAFFLE_FROZEN: 'ADMIN_RAFFLES_STATUS_FROZEN',
}


def cabinet_admin_url(path: str) -> str | None:
    """Адрес страницы админки кабинета для кнопки WebApp (только https) или ``None``.

    Основа — мини-приложение (``MINIAPP_CUSTOM_URL``/``MINIAPP_PURCHASE_URL``), иначе ``CABINET_URL``.
    """
    base = settings.get_main_menu_miniapp_url() or settings._normalized_cabinet_url()
    if not base:
        return None
    parts = urlsplit(base.strip())
    if parts.scheme != 'https' or not parts.netloc:
        return None
    return urlunsplit((parts.scheme, parts.netloc, parts.path.rstrip('/') + path, parts.query, ''))


async def _listed_raffles(db: AsyncSession) -> list[Raffle]:
    result = await db.execute(
        select(Raffle)
        .where(Raffle.status.in_((RAFFLE_DRAFT, RAFFLE_ACTIVE, RAFFLE_FROZEN)))
        .order_by(Raffle.draw_at, Raffle.id)
        .limit(MAX_LISTED)
    )
    return list(result.scalars().all())


async def build_raffles_screen(db: AsyncSession, language: str) -> tuple[str, types.InlineKeyboardMarkup]:
    texts = get_texts(language)
    raffles = await _listed_raffles(db)
    ids = [raffle.id for raffle in raffles]
    tickets = await ticket_status_counts(db, ids) if ids else {}
    participants = await participant_counts(db, ids) if ids else {}
    lines = [texts.t('ADMIN_RAFFLES_TITLE')]
    if not raffles:
        lines.append(texts.t('ADMIN_RAFFLES_EMPTY'))
    for raffle in raffles:
        counts = tickets.get(raffle.id, {})
        status = texts.t(_STATUS_KEYS[raffle.status])
        if not raffle.is_published:
            status += texts.t('ADMIN_RAFFLES_UNPUBLISHED')
        lines.append(
            texts.t('ADMIN_RAFFLES_ITEM').format(
                title=html.escape(pick_text(raffle.title_i18n, language) or f'#{raffle.id}'),
                status=status,
                ends=format_local_datetime(raffle.accrual_ends_at, '%d.%m.%Y %H:%M'),
                draw=format_local_datetime(raffle.draw_at, '%d.%m.%Y %H:%M'),
                tickets=sum(counts.get(s, 0) for s in (*LIVE_TICKET_STATUSES, TICKET_WON)),
                participants=participants.get(raffle.id, 0),
            )
        )

    rows: list[list[types.InlineKeyboardButton]] = []
    list_url = cabinet_admin_url('/admin/raffles')
    if list_url:
        rows.append(
            [
                types.InlineKeyboardButton(
                    text=texts.t('ADMIN_RAFFLES_OPEN_CABINET'), web_app=types.WebAppInfo(url=list_url)
                )
            ]
        )
        for raffle in raffles[:MAX_WEBAPP_BUTTONS]:
            url = cabinet_admin_url(f'/admin/raffles/{raffle.id}')
            title = pick_text(raffle.title_i18n, language) or f'#{raffle.id}'
            rows.append([types.InlineKeyboardButton(text=f'🎟 {title}'[:64], web_app=types.WebAppInfo(url=url))])
    else:
        lines.append(texts.t('ADMIN_RAFFLES_NO_CABINET_URL'))
    rows.append([types.InlineKeyboardButton(text=texts.t('ADMIN_RAFFLES_REFRESH'), callback_data=CB_ADMIN_RAFFLES)])
    rows.append([types.InlineKeyboardButton(text=texts.BACK, callback_data='admin_panel')])
    return '\n\n'.join(lines), types.InlineKeyboardMarkup(inline_keyboard=rows)


@admin_required
@error_handler
async def show_admin_raffles(callback: types.CallbackQuery, db_user: User, db: AsyncSession):
    texts = get_texts(db_user.language)
    allowed, _reason = await PermissionService.check_permission(db, db_user, 'raffle:read')
    if not allowed:
        await callback.answer(texts.ACCESS_DENIED, show_alert=True)
        return
    text, keyboard = await build_raffles_screen(db, db_user.language)
    try:
        await callback.message.edit_text(text, reply_markup=keyboard, parse_mode='HTML')
    except TelegramBadRequest as error:
        if 'message is not modified' not in str(error).lower():
            raise
    await callback.answer()


def register_handlers(dp: Dispatcher) -> None:
    dp.callback_query.register(show_admin_raffles, F.data == CB_ADMIN_RAFFLES)
