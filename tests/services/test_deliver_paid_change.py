"""Оплаченное изменение доходит до панели или остаётся в очереди, а строки сессии остаются читаемыми."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.services import remnawave_retry_queue as module


class _Session:
    def __init__(self):
        self.rollback = AsyncMock()
        self.refresh = AsyncMock()

    def __iter__(self):
        return iter(())


@pytest.fixture
def queued(monkeypatch):
    calls = []
    monkeypatch.setattr(module.remnawave_retry_queue, 'enqueue', lambda **kwargs: calls.append(kwargs))
    monkeypatch.setattr(module.settings, 'SALES_MODE', 'classic', raising=False)
    return calls


def _rows():
    return SimpleNamespace(id=7, remnawave_id=70), SimpleNamespace(id=3, remnawave_id=70)


@pytest.mark.parametrize('failure', [{'return_value': None}, {'side_effect': RuntimeError('panel is down')}])
async def test_failed_panel_leaves_the_change_in_the_queue(queued, failure):
    subscription, user = _rows()
    db = _Session()
    service = SimpleNamespace(update_remnawave_user=AsyncMock(**failure))

    result = await module.deliver_paid_change(
        service, db, subscription, user, create=False, reset_traffic=True, reset_reason='renewal'
    )

    assert result is None
    db.rollback.assert_awaited_once()
    assert [call.args[0] for call in db.refresh.await_args_list] == [subscription, user]
    assert queued == [
        {
            'subscription_id': 7,
            'user_id': 3,
            'action': 'update',
            'reset_traffic': True,
            'reset_reason': 'renewal',
            'reset_attempts': True,
        }
    ]


async def test_accepted_change_is_not_queued(queued):
    subscription, user = _rows()
    panel_user = object()
    service = SimpleNamespace(create_remnawave_user=AsyncMock(return_value=panel_user))

    assert await module.deliver_paid_change(service, _Session(), subscription, user, create=True) is panel_user
    assert queued == []
