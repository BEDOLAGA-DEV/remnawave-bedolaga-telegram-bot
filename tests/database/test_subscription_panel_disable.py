"""Отключение из панели снимают только панель и админ.

Подписку, отключённую в панели (лимитер устройств, админ в панели), бот раньше
включал обратно любым своим действием: продлением (на бесплатном тарифе — за
0 ₽), покупкой, промокодом, докупкой, возвращением в канал. Статус
присваивается напрямую в десятках мест, поэтому стережёт одна точка — проверка
статуса в модели — по метке ``panel_disabled_at``.
"""

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest

from app.database.crud.subscription import deactivate_subscription, reactivate_subscription
from app.database.models import Subscription, SubscriptionStatus
from app.external import remnawave_status_requests
from app.services.panel_sync import ADMIN_PULL, BULK_SNAPSHOT, ROUTINE, WEBHOOK, project_onto_subscription
from app.services.panel_sync.projection import PanelSnapshot
from app.services.traffic_accounting_service import stage_authorized_activation


def _subscription(status: str = SubscriptionStatus.ACTIVE.value) -> Subscription:
    return Subscription(id=1, status=status, is_trial=False, end_date=datetime.now(UTC) + timedelta(days=10))


def _panel_disabled() -> Subscription:
    subscription = _subscription(SubscriptionStatus.DISABLED.value)
    subscription.panel_disabled_at = datetime.now(UTC)
    return subscription


@pytest.mark.parametrize(
    'status',
    [
        SubscriptionStatus.ACTIVE.value,
        SubscriptionStatus.TRIAL.value,
        SubscriptionStatus.LIMITED.value,
        SubscriptionStatus.EXPIRED.value,
    ],
)
def test_no_status_assignment_lifts_a_panel_disable(status):
    """Прямое присваивание статуса (покупка, продление, промокод, докупка) подписку не включает."""
    subscription = _panel_disabled()

    subscription.status = status

    assert subscription.status == SubscriptionStatus.DISABLED.value
    assert subscription.panel_disabled_at is not None


def test_held_status_keeps_a_channel_pause_mark():
    """Удержанный статус — не смена статуса: метка паузы за канал от этого не стирается."""
    subscription = _panel_disabled()
    subscription.channel_paused_at = datetime.now(UTC)

    subscription.status = SubscriptionStatus.ACTIVE.value

    assert subscription.channel_paused_at is not None


def test_without_the_mark_status_changes_as_before():
    subscription = _subscription(SubscriptionStatus.DISABLED.value)

    subscription.status = SubscriptionStatus.ACTIVE.value

    assert subscription.status == SubscriptionStatus.ACTIVE.value


async def test_panel_disable_marks_the_subscription():
    subscription = _subscription()

    await deactivate_subscription(AsyncMock(), subscription, commit=False, panel_disable=True)

    assert subscription.status == SubscriptionStatus.DISABLED.value
    assert subscription.panel_disabled_at is not None
    assert subscription.channel_paused_at is None


async def test_other_disables_do_not_mark_and_do_not_drop_the_mark():
    plain = _subscription()
    await deactivate_subscription(AsyncMock(), plain, commit=False)
    assert plain.panel_disabled_at is None

    marked = _panel_disabled()
    await deactivate_subscription(AsyncMock(), marked, commit=False)
    assert marked.panel_disabled_at is not None


async def test_reactivation_keeps_a_panel_disable():
    subscription = _panel_disabled()

    await reactivate_subscription(AsyncMock(), subscription, commit=False)

    assert subscription.status == SubscriptionStatus.DISABLED.value
    assert subscription.panel_disabled_at is not None


async def test_admin_activation_lifts_a_panel_disable():
    subscription = _panel_disabled()
    db = AsyncMock()
    db.scalar = AsyncMock(return_value='legacy')

    await stage_authorized_activation(db, subscription)
    subscription.status = SubscriptionStatus.ACTIVE.value

    assert subscription.panel_disabled_at is None
    assert subscription.status == SubscriptionStatus.ACTIVE.value


def _snapshot(status: str) -> PanelSnapshot:
    return PanelSnapshot(status=status, expire_at=datetime.now(UTC) + timedelta(days=10))


@pytest.mark.parametrize('policy', [ROUTINE, BULK_SNAPSHOT, ADMIN_PULL], ids=lambda p: p.name)
def test_fresh_panel_snapshot_of_an_enabled_account_lifts_the_mark(policy):
    """Включили в панели, а событие потерялось: сверка с панелью снимает отметку."""
    subscription = _panel_disabled()

    changed = project_onto_subscription(subscription, _snapshot('ACTIVE'), policy=policy)

    assert subscription.panel_disabled_at is None
    assert subscription.status == SubscriptionStatus.ACTIVE.value
    assert {'panel_disabled_at', 'status'} <= changed


def test_panel_event_does_not_lift_the_mark():
    """Событию нельзя верить на слово: оно бывает старше отключения."""
    subscription = _panel_disabled()

    changed = project_onto_subscription(subscription, _snapshot('ACTIVE'), policy=WEBHOOK)

    assert subscription.panel_disabled_at is not None
    assert subscription.status == SubscriptionStatus.DISABLED.value
    assert 'status' not in changed


@pytest.mark.parametrize('status', ['DISABLED', 'EXPIRED', None])
def test_snapshot_that_does_not_show_an_enabled_account_keeps_the_mark(status):
    subscription = _panel_disabled()

    project_onto_subscription(subscription, _snapshot(status), policy=BULK_SNAPSHOT)

    assert subscription.panel_disabled_at is not None
    assert subscription.status == SubscriptionStatus.DISABLED.value


class TestStatusRequests:
    @pytest.fixture(autouse=True)
    def _clean(self):
        remnawave_status_requests.clear()
        yield
        remnawave_status_requests.clear()

    def test_requested_disable_is_remembered_until_an_enable(self):
        remnawave_status_requests.note_disable_requested(7)
        assert remnawave_status_requests.disable_was_requested(7)
        assert not remnawave_status_requests.disable_was_requested(8)

        remnawave_status_requests.note_enable_done(7)
        assert not remnawave_status_requests.disable_was_requested(7)

    def test_request_expires(self, monkeypatch):
        clock = [1000.0]
        monkeypatch.setattr(remnawave_status_requests.time, 'monotonic', lambda: clock[0])
        remnawave_status_requests.note_disable_requested(7)

        clock[0] += remnawave_status_requests._TTL_SECONDS
        assert not remnawave_status_requests.disable_was_requested(7)

    def test_overflow_forgets_the_oldest(self, monkeypatch):
        monkeypatch.setattr(remnawave_status_requests, '_MAX_ENTRIES', 2)
        for panel_user_id in (1, 2, 3):
            remnawave_status_requests.note_disable_requested(panel_user_id)

        assert not remnawave_status_requests.disable_was_requested(1)
        assert remnawave_status_requests.disable_was_requested(2)
        assert remnawave_status_requests.disable_was_requested(3)


class TestChannelCheckButton:
    """Четвёртый путь реподписки — кнопка «Я подписался» (``required_sub_channel_check``)."""

    @staticmethod
    def _trial(status: str = SubscriptionStatus.DISABLED.value) -> Subscription:
        subscription = _subscription(status)
        subscription.is_trial = True
        return subscription

    def test_lifts_only_the_channel_pause(self):
        from app.handlers.start import _lift_channel_paused_trials

        paused = self._trial()
        paused.channel_paused_at = datetime.now(UTC)
        admin_disabled = self._trial()
        panel_disabled = self._trial()
        panel_disabled.panel_disabled_at = datetime.now(UTC)

        assert _lift_channel_paused_trials([paused, admin_disabled, panel_disabled])

        assert paused.status == SubscriptionStatus.ACTIVE.value
        assert admin_disabled.status == SubscriptionStatus.DISABLED.value
        assert panel_disabled.status == SubscriptionStatus.DISABLED.value

    def test_reports_nothing_restored_when_only_others_are_disabled(self):
        from app.handlers.start import _lift_channel_paused_trials

        both = self._trial()
        both.channel_paused_at = datetime.now(UTC)
        both.panel_disabled_at = datetime.now(UTC)

        assert not _lift_channel_paused_trials([self._trial(), both])
        assert both.status == SubscriptionStatus.DISABLED.value
