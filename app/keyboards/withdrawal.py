"""Кнопки заявки на вывод реферального баланса — одни на уведомление и карточку.

Уведомление уходит в личку админа или в групповой админ-чат, карточка
открывается из списка заявок в админке. Набор зависит от роли получателя:

- ``admin`` — действия по статусу, «Профиль пользователя» (по id из базы, как
  в карточке пользователя) и, если попросили, «⬅️ К списку»;
- ``group`` — только действия: в общем чате админку не открывают, а получателя
  не определить (privacy mode);
- ``moderator`` / ``none`` — ничего: одобрение только для админа
  (``@admin_required``), модератору кнопки отвечали бы «нет доступа».

Кнопки для группы обязаны быть в ``group_callbacks`` — иначе фильтр чатов их
заглушит; сторож в тестах это проверяет.
"""

from __future__ import annotations

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from app.database.models import WithdrawalRequestStatus
from app.localization.texts import get_texts


# Одобрение заявки с риском не ниже порога. Префикс намеренно продолжает
# ``admin_withdrawal_approve_``: кнопку принимает тот же обработчик, и она уже
# разрешена в групповом админ-чате (group_callbacks).
RISK_APPROVE_CALLBACK_PREFIX = 'admin_withdrawal_approve_risk_'


def _actions(
    request_id: int, status: str, language: str = 'ru', *, confirm_risk: bool = False
) -> list[InlineKeyboardButton]:
    if status == WithdrawalRequestStatus.PENDING.value:
        approve = (
            InlineKeyboardButton(
                text=get_texts(language).t('ADMIN_WITHDRAWAL_UI_RISK_APPROVE', '⚠️ Одобрить несмотря на риск'),
                callback_data=f'{RISK_APPROVE_CALLBACK_PREFIX}{request_id}',
            )
            if confirm_risk
            else InlineKeyboardButton(
                text=get_texts(language).t('ADMIN_WITHDRAWAL_UI_019', '✅ Одобрить'),
                callback_data=f'admin_withdrawal_approve_{request_id}',
            )
        )
        return [
            approve,
            InlineKeyboardButton(
                text=get_texts(language).t('ADMIN_WITHDRAWAL_UI_020', '❌ Отклонить'),
                callback_data=f'admin_withdrawal_reject_{request_id}',
            ),
        ]
    if status == WithdrawalRequestStatus.APPROVED.value:
        return [
            InlineKeyboardButton(
                text=get_texts(language).t('ADMIN_WITHDRAWAL_UI_021', '✅ Деньги переведены'),
                callback_data=f'admin_withdrawal_complete_{request_id}',
            )
        ]
    return []


def get_withdrawal_request_keyboard(
    request_id: int,
    status: str,
    *,
    user_db_id: int | None = None,
    role: str = 'admin',
    navigation: bool = False,
    language: str = 'ru',
    confirm_risk: bool = False,
) -> InlineKeyboardMarkup | None:
    """Клавиатура заявки по её статусу и роли получателя; ``None`` — кнопок нет.

    ``confirm_risk`` — вместо «Одобрить» показать «Одобрить несмотря на риск».
    """
    if role not in ('admin', 'group'):
        return None

    rows: list[list[InlineKeyboardButton]] = []
    actions = _actions(request_id, status, language=language, confirm_risk=confirm_risk)
    if actions:
        rows.append(actions)

    if role == 'admin':
        if user_db_id:
            rows.append(
                [
                    InlineKeyboardButton(
                        text=get_texts(language).t('ADMIN_WITHDRAWAL_UI_022', '👤 Профиль пользователя'),
                        callback_data=f'admin_user_manage_{user_db_id}',
                    )
                ]
            )
        if navigation:
            rows.append(
                [
                    InlineKeyboardButton(
                        text=get_texts(language).t('ADMIN_WITHDRAWAL_UI_023', '⬅️ К списку'),
                        callback_data='admin_withdrawal_requests',
                    )
                ]
            )

    return InlineKeyboardMarkup(inline_keyboard=rows) if rows else None
