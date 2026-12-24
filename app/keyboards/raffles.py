"""Клавиатуры раздела «Розыгрыш» в боте. Все callback_data — с префиксом ``rf:`` и ≤64 байт."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from typing import Any

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from app.localization.texts import get_texts
from app.services.raffle.constants import PROFILE_CODE_BY_FIELD, PROFILE_FIELDS


# --- callback_data -----------------------------------------------------------------

CB_MENU = 'rf:m'
CB_PROFILE = 'rf:p'
CB_PD_CONSENT = 'rf:pp'
CB_PD_CONSENT_YES = 'rf:ppy'
CB_DELETE = 'rf:pd'
CB_DELETE_YES = 'rf:pdy'
CB_CANCEL = 'rf:x'
CB_TOPUP = 'balance_topup'
CB_MAIN_MENU = 'back_to_menu'


def cb_view(raffle_id: int) -> str:
    return f'rf:v:{raffle_id}'


def cb_rules(raffle_id: int, page: int = 0) -> str:
    return f'rf:r:{raffle_id}:{page}'


def cb_tickets(raffle_id: int, page: int = 1) -> str:
    return f'rf:t:{raffle_id}:{page}'


def cb_edit_field(code: str) -> str:
    return f'rf:pe:{code}'


def cb_contact(channel: str) -> str:
    return f'rf:pc:{channel}'


def cb_accept_rules(raffle_id: int) -> str:
    return f'rf:pa:{raffle_id}'


def field_label(texts: Any, field: str) -> str:
    return texts.t(f'RAFFLE_FIELD_{field.upper()}')


def contact_label(texts: Any, channel: str) -> str:
    return texts.t(f'RAFFLE_CONTACT_{channel.upper()}')


def _rows(buttons: Iterable[InlineKeyboardButton], per_row: int = 1) -> list[list[InlineKeyboardButton]]:
    buttons = list(buttons)
    return [buttons[i : i + per_row] for i in range(0, len(buttons), per_row)]


# --- Экраны --------------------------------------------------------------------------


def list_keyboard(language: str, items: Sequence[Mapping[str, Any]]) -> InlineKeyboardMarkup:
    texts = get_texts(language)
    rows = [
        [
            InlineKeyboardButton(
                text=texts.t('RAFFLE_LIST_ITEM_BUTTON').format(
                    title=item['title'] or f'#{item["id"]}', tickets=item['my_tickets']['total']
                ),
                callback_data=cb_view(item['id']),
            )
        ]
        for item in items
    ]
    rows.append([InlineKeyboardButton(text=texts.BACK, callback_data=CB_MAIN_MENU)])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def card_keyboard(
    language: str, raffle_id: int, *, show_profile: bool, show_topup: bool, has_rules: bool, single: bool
) -> InlineKeyboardMarkup:
    texts = get_texts(language)
    rows = [[InlineKeyboardButton(text=texts.t('RAFFLE_BUTTON_MY_TICKETS'), callback_data=cb_tickets(raffle_id))]]
    if show_profile:
        rows.append([InlineKeyboardButton(text=texts.t('RAFFLE_BUTTON_PROFILE'), callback_data=CB_PROFILE)])
    if show_topup:
        rows.append([InlineKeyboardButton(text=texts.t('RAFFLE_BUTTON_TOPUP'), callback_data=CB_TOPUP)])
    if has_rules:
        rows.append([InlineKeyboardButton(text=texts.t('RAFFLE_BUTTON_RULES'), callback_data=cb_rules(raffle_id))])
    if single:
        rows.append([InlineKeyboardButton(text=texts.BACK, callback_data=CB_MAIN_MENU)])
    else:
        rows.append([InlineKeyboardButton(text=texts.t('RAFFLE_BUTTON_BACK_TO_LIST'), callback_data=CB_MENU)])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def pager_keyboard(
    language: str, raffle_id: int, page: int, pages: int, make_cb, *, first_page: int
) -> InlineKeyboardMarkup:
    """Листалка правил (страницы с 0) и билетов (страницы с 1)."""
    texts = get_texts(language)
    nav: list[InlineKeyboardButton] = []
    if page > first_page:
        nav.append(InlineKeyboardButton(text=texts.t('RAFFLE_PAGE_PREV'), callback_data=make_cb(raffle_id, page - 1)))
    if page < pages - 1 + first_page:
        nav.append(InlineKeyboardButton(text=texts.t('RAFFLE_PAGE_NEXT'), callback_data=make_cb(raffle_id, page + 1)))
    rows = [nav] if nav else []
    rows.append([InlineKeyboardButton(text=texts.t('RAFFLE_BUTTON_BACK_TO_RAFFLE'), callback_data=cb_view(raffle_id))])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def profile_keyboard(
    language: str,
    *,
    config: Mapping[str, Mapping[str, bool]],
    exists: bool,
    pending_rules: Sequence[tuple[int, str]],
    back_raffle_id: int | None,
) -> InlineKeyboardMarkup:
    texts = get_texts(language)
    buttons: list[InlineKeyboardButton] = []
    if not exists:
        buttons.append(InlineKeyboardButton(text=texts.t('RAFFLE_BUTTON_PD_CONSENT'), callback_data=CB_PD_CONSENT))
    else:
        for field in PROFILE_FIELDS:
            if not config.get(field, {}).get('enabled'):
                continue
            buttons.append(
                InlineKeyboardButton(
                    text=texts.t('RAFFLE_BUTTON_EDIT_FIELD').format(field=field_label(texts, field)),
                    callback_data=cb_edit_field(PROFILE_CODE_BY_FIELD[field]),
                )
            )
    rows = _rows(buttons, per_row=2)
    for raffle_id, title in pending_rules:
        rows.append(
            [
                InlineKeyboardButton(
                    text=texts.t('RAFFLE_BUTTON_ACCEPT_RULES').format(title=title[:40]),
                    callback_data=cb_accept_rules(raffle_id),
                )
            ]
        )
    if exists:
        rows.append([InlineKeyboardButton(text=texts.t('RAFFLE_BUTTON_DELETE_PROFILE'), callback_data=CB_DELETE)])
    back = cb_view(back_raffle_id) if back_raffle_id is not None else CB_MENU
    rows.append([InlineKeyboardButton(text=texts.BACK, callback_data=back)])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def contact_keyboard(language: str, channels: Sequence[str]) -> InlineKeyboardMarkup:
    texts = get_texts(language)
    rows = [
        [InlineKeyboardButton(text=contact_label(texts, channel), callback_data=cb_contact(channel))]
        for channel in channels
    ]
    rows.append([InlineKeyboardButton(text=texts.t('RAFFLE_BUTTON_CANCEL'), callback_data=CB_CANCEL)])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def cancel_keyboard(language: str) -> InlineKeyboardMarkup:
    texts = get_texts(language)
    return InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text=texts.t('RAFFLE_BUTTON_CANCEL'), callback_data=CB_CANCEL)]]
    )


def consent_keyboard(language: str) -> InlineKeyboardMarkup:
    texts = get_texts(language)
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=texts.t('RAFFLE_BUTTON_AGREE'), callback_data=CB_PD_CONSENT_YES)],
            [InlineKeyboardButton(text=texts.t('RAFFLE_BUTTON_CANCEL'), callback_data=CB_PROFILE)],
        ]
    )


def delete_confirm_keyboard(language: str) -> InlineKeyboardMarkup:
    texts = get_texts(language)
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=texts.t('RAFFLE_BUTTON_CONFIRM_DELETE'), callback_data=CB_DELETE_YES)],
            [InlineKeyboardButton(text=texts.t('RAFFLE_BUTTON_CANCEL'), callback_data=CB_PROFILE)],
        ]
    )


def back_to_profile_keyboard(language: str) -> InlineKeyboardMarkup:
    texts = get_texts(language)
    return InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text=texts.t('RAFFLE_BUTTON_PROFILE'), callback_data=CB_PROFILE)]]
    )
