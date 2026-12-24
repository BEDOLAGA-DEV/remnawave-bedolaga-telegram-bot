"""Значение секретной настройки не видно ни в журнале, ни в истории настроек."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from structlog.testing import capture_logs

from app.services import system_settings_service as module
from app.services.system_settings_service import bot_configuration_service


SECRET = 'live_secret_value_123'


def test_failed_apply_does_not_log_the_secret(monkeypatch):
    class Refusing:
        def __setattr__(self, key, value):
            raise ValueError(f'bad value {value}')

    monkeypatch.setattr(module, 'settings', Refusing())
    monkeypatch.setattr(bot_configuration_service, 'is_env_locked', classmethod(lambda cls, key: False), raising=False)

    with capture_logs() as records:
        bot_configuration_service._apply_to_settings('YOOKASSA_SECRET_KEY', SECRET)

    assert [record['event'] for record in records] == ['Не удалось применить значение']
    assert SECRET not in str(records)


def test_proxy_credentials_are_hidden_in_human_format():
    shown = bot_configuration_service.format_value_human('PROXY_URL', 'socks5://user:pa55@10.0.0.1:1080', language='ru')

    assert 'pa55' not in shown and '10.0.0.1:1080' in shown


@pytest.mark.asyncio
@pytest.mark.parametrize('broken', [False, True])
async def test_settings_history_masks_secrets(monkeypatch, broken):
    from app.handlers.admin.bot_configuration import show_settings_history

    if broken:
        monkeypatch.setattr(
            bot_configuration_service, 'deserialize_value', MagicMock(side_effect=ValueError('unreadable'))
        )
    row = SimpleNamespace(
        key='YOOKASSA_SECRET_KEY', value=SECRET, updated_at=datetime.now(UTC), created_at=datetime.now(UTC)
    )
    result = MagicMock()
    result.scalars.return_value.all.return_value = [row]
    callback = SimpleNamespace(message=SimpleNamespace(edit_text=AsyncMock()), answer=AsyncMock())

    raw = show_settings_history.__wrapped__.__wrapped__
    await raw(callback, SimpleNamespace(language='ru'), SimpleNamespace(execute=AsyncMock(return_value=result)), None)

    text = callback.message.edit_text.await_args.args[0]
    assert 'YOOKASSA_SECRET_KEY' in text
    assert SECRET not in text
    assert bot_configuration_service.SECRET_MASK in text
