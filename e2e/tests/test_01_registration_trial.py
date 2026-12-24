"""Сценарий 1: регистрация (кабинет по email, бот по /start) и пробный период до панели."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from e2e.tests.support import GIB, BotChat, Stand, expect, wait_until


def _parse(ts: str) -> datetime:
    return datetime.fromisoformat(ts.replace('Z', '+00:00'))


def assert_panel_matches(stand: Stand, sub: dict[str, Any]) -> dict[str, Any]:
    """Пользователь панели совпадает с подпиской бота: срок, трафик, устройства, сквады."""
    panel_user = stand.panel.user_of(sub)
    assert panel_user['status'] == 'ACTIVE', panel_user['status']
    drift = abs((_parse(panel_user['expireAt']) - sub['end_date']).total_seconds())
    assert drift < 120, f'срок в панели {panel_user["expireAt"]} ≠ в боте {sub["end_date"]}'
    assert panel_user['trafficLimitBytes'] == sub['traffic_limit_gb'] * GIB
    assert panel_user['hwidDeviceLimit'] == sub['device_limit']
    squads = {sq['uuid'] for sq in panel_user['activeInternalSquads']}
    assert squads, 'у пользователя панели нет ни одного сквада'
    return panel_user


def test_cabinet_email_registration_then_trial(stand: Stand, catalog: dict[str, Any]) -> None:
    cabinet = stand.cabinet()
    user = cabinet.register_email()
    row = stand.db.user(user.id)
    assert row['email'] == user.email
    assert row['telegram_id'] is None
    assert stand.db.subscriptions(user.id) == []

    info = expect(cabinet.get('/subscription/trial'))
    assert info['is_available'] is True, info
    assert info['requires_payment'] is False

    started = datetime.now(UTC)
    data = expect(cabinet.post('/subscription/trial', {}))
    assert data['is_trial'] is True
    assert data['is_active'] is True
    assert data['traffic_limit_gb'] == info['traffic_limit_gb']
    assert data['device_limit'] == info['device_limit']

    (sub,) = stand.db.subscriptions(user.id)
    assert sub['is_trial'] is True
    assert sub['status'] == 'active'
    expected_end = started + timedelta(days=info['duration_days'])
    assert abs((sub['end_date'] - expected_end).total_seconds()) < 300
    panel_user = assert_panel_matches(stand, sub)
    assert panel_user['email'] == user.email

    # Повторный триал запрещён, второй подписки не появляется.
    again = cabinet.post('/subscription/trial', {})
    assert again.status_code == 400, again.text
    assert len(stand.db.subscriptions(user.id)) == 1


def test_bot_start_registers_user_and_activates_trial(stand: Stand, catalog: dict[str, Any]) -> None:
    chat = BotChat(stand)
    chat.send_text('/start', button='menu_trial')
    user = wait_until(lambda: stand.db.user_by_telegram(chat.user.id), what='пользователь бота создан в БД')
    assert user['first_name'] == chat.user.first_name

    chat.press('menu_trial', button='trial_activate')
    chat.press('trial_activate', button='back_to_menu', timeout=60)

    sub = wait_until(
        lambda: next((s for s in stand.db.subscriptions(user['id']) if s['remnawave_id']), None),
        what='триальная подписка привязана к панели',
    )
    assert sub['is_trial'] is True
    panel_user = assert_panel_matches(stand, sub)
    assert panel_user['telegramId'] == chat.user.id

    # Админ получает уведомление об активации триала в служебный чат.
    wait_until(
        lambda: stand.tg.calls(chat_id=stand.admin_chat_id, method='sendMessage'),
        what='уведомление админам',
    )
