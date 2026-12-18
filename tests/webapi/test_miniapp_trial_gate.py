"""Мини-приложение решает о триале тем же гейтом, что бот и кабинет.

Раньше у него была своя проверка: только «платил ли» и «есть ли активная
подписка». Она не видела отметку о полученном триале и игнорировала админский
сброс (`trial_reset_at`).
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from app.config import settings
from app.database.models import User
from app.webapi.routes.miniapp import _is_trial_available_for_user


NOW = datetime.now(UTC)


@pytest.fixture(autouse=True)
def trial_enabled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, 'TRIAL_DURATION_DAYS', 3)
    monkeypatch.setattr(settings, 'TRIAL_DISABLED_FOR', 'none')


def _user(**extra) -> User:
    user = User(telegram_id=1, status='active', language='ru', balance_kopeks=0, **extra)
    user.subscriptions = []
    return user


def test_miniapp_trial_closed_by_trial_mark_without_subscriptions() -> None:
    assert _is_trial_available_for_user(_user(trial_used_at=NOW - timedelta(days=3))) is False


def test_miniapp_trial_reopened_by_admin_reset() -> None:
    user = _user(has_had_paid_subscription=True, trial_reset_at=NOW - timedelta(hours=1))

    assert _is_trial_available_for_user(user) is True


def test_miniapp_trial_available_for_new_user() -> None:
    assert _is_trial_available_for_user(_user()) is True
