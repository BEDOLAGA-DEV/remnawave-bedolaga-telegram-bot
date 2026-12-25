"""Пробную подписку человек в боте удалить не может.

Удаление истёкшего триала открывало дорогу к новому: строка подписки была
единственным следом полученного триала. Кнопки удаления у триала нет, а
подтверждение и само удаление (callback можно прислать и без кнопки)
отказывают.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.database.models import SubscriptionStatus
from app.handlers.subscription import my_subscriptions
from app.handlers.subscription.my_subscriptions import _build_subscription_detail_keyboard


def _subscription(*, is_trial: bool) -> SimpleNamespace:
    return SimpleNamespace(
        id=99,
        user_id=1,
        tariff_id=None,
        tariff=None,
        is_trial=is_trial,
        status=SubscriptionStatus.EXPIRED.value,
        actual_status=SubscriptionStatus.EXPIRED.value,
    )


def _callbacks(keyboard) -> list[str]:
    return [button.callback_data for row in keyboard.inline_keyboard for button in row]


@pytest.fixture
def deleter(monkeypatch):
    mock = AsyncMock()
    monkeypatch.setattr('app.services.subscription_deletion_service.delete_subscription_record', mock)
    monkeypatch.setattr(my_subscriptions, 'show_my_subscriptions', AsyncMock())
    return mock


def test_expired_trial_card_has_no_delete_button() -> None:
    callbacks = _callbacks(_build_subscription_detail_keyboard(sub_id=99, sub=_subscription(is_trial=True)))

    assert 'sub_del:99' not in callbacks


def test_expired_regular_card_keeps_delete_button() -> None:
    callbacks = _callbacks(_build_subscription_detail_keyboard(sub_id=99, sub=_subscription(is_trial=False)))

    assert 'sub_del:99' in callbacks


async def test_trial_delete_execute_is_refused(monkeypatch, deleter) -> None:
    monkeypatch.setattr(
        my_subscriptions, 'get_subscription_by_id_for_user', AsyncMock(return_value=_subscription(is_trial=True))
    )
    callback = SimpleNamespace(data='sub_del_yes:99', answer=AsyncMock())

    await my_subscriptions.handle_subscription_delete_execute(
        callback, SimpleNamespace(id=7, language='ru'), AsyncMock(), AsyncMock()
    )

    deleter.assert_not_awaited()
    callback.answer.assert_awaited_once_with('Пробную подписку удалить нельзя', show_alert=True)
    my_subscriptions.show_my_subscriptions.assert_not_awaited()


async def test_trial_delete_confirm_is_refused(monkeypatch, deleter) -> None:
    monkeypatch.setattr(
        my_subscriptions, 'get_subscription_by_id_for_user', AsyncMock(return_value=_subscription(is_trial=True))
    )
    message = SimpleNamespace(edit_text=AsyncMock())
    callback = SimpleNamespace(data='sub_del:99', answer=AsyncMock(), message=message)

    await my_subscriptions.handle_subscription_delete_confirm(
        callback, SimpleNamespace(id=7, language='ru'), AsyncMock(), AsyncMock()
    )

    message.edit_text.assert_not_awaited()
    callback.answer.assert_awaited_once_with('Пробную подписку удалить нельзя', show_alert=True)
