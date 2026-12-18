from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from app.database.crud import subscription as subscription_crud


async def test_create_trial_subscription_uses_all_available_squads_by_default(monkeypatch):
    db = Mock()
    db.add = Mock()
    db.commit = AsyncMock()
    db.refresh = AsyncMock()
    owner = SimpleNamespace(trial_used_at=None)
    db.get = AsyncMock(return_value=owner)

    monkeypatch.setattr('app.database.crud.subscription.get_subscription_by_user_id', AsyncMock(return_value=None))
    monkeypatch.setattr('app.database.crud.subscription.generate_unique_short_id', AsyncMock(return_value='abc123'))
    monkeypatch.setattr(
        'app.database.crud.server_squad.get_available_server_squads',
        AsyncMock(
            return_value=[
                SimpleNamespace(squad_uuid='fi-uuid'),
                SimpleNamespace(squad_uuid='ru-uuid'),
            ]
        ),
    )
    get_server_ids_mock = AsyncMock(return_value=[11, 12])
    add_user_to_servers_mock = AsyncMock()
    monkeypatch.setattr('app.database.crud.server_squad.get_server_ids_by_uuids', get_server_ids_mock)
    monkeypatch.setattr('app.database.crud.server_squad.add_user_to_servers', add_user_to_servers_mock)

    subscription = await subscription_crud.create_trial_subscription(
        db,
        user_id=1,
        duration_days=14,
        traffic_limit_gb=100,
        device_limit=5,
    )

    assert subscription.connected_squads == ['fi-uuid', 'ru-uuid']
    assert owner.trial_used_at is not None
    db.add.assert_called_once_with(subscription)
    db.commit.assert_awaited_once()
    db.refresh.assert_awaited_once_with(subscription)
    get_server_ids_mock.assert_awaited_once_with(db, ['fi-uuid', 'ru-uuid'])
    add_user_to_servers_mock.assert_awaited_once_with(db, [11, 12])


async def test_extend_subscription_convert_trial_false_keeps_trial(monkeypatch):
    """Bug #629889 guardrail: subscription_crud.extend_subscription(tariff_id=..., convert_trial=False)
    must NOT clear is_trial. A free relabel keeps the sub a trial so it stays gated
    out of try_auto_extend_expired_after_topup and never self-renews to a full period.
    """
    from datetime import UTC, datetime, timedelta

    monkeypatch.setattr('app.database.crud.subscription._lock_subscription_row', AsyncMock())
    monkeypatch.setattr('app.database.crud.subscription._housekeep_expired_purchases', AsyncMock())
    monkeypatch.setattr('app.services.grace_access_echo.undo_grace_overlay_echo', AsyncMock(return_value=set()))
    monkeypatch.setattr('app.database.crud.subscription.clear_notifications', AsyncMock())
    monkeypatch.setattr(
        'app.database.crud.tariff.get_tariff_by_id', AsyncMock(return_value=SimpleNamespace(is_daily=False))
    )
    deactivate_mock = AsyncMock(return_value=[])
    monkeypatch.setattr('app.database.crud.subscription.deactivate_user_trial_subscriptions', deactivate_mock)

    db = AsyncMock()
    db.flush = AsyncMock()

    now = datetime.now(UTC)
    sub = SimpleNamespace(
        id=1,
        user_id=7,
        status='trial',
        is_trial=True,
        start_date=now,
        end_date=now + timedelta(days=1),
        tariff_id=1,
        traffic_limit_gb=10,
        traffic_used_gb=0.0,
        device_limit=1,
        connected_squads=[],
        purchased_traffic_gb=0,
        updated_at=now,
    )

    result = await subscription_crud.extend_subscription(db, sub, 14, tariff_id=2, convert_trial=False, commit=False)

    assert result.is_trial is True  # NOT converted on a free relabel
    assert result.tariff_id == 2  # the relabel still applied
    deactivate_mock.assert_not_awaited()  # other trials not killed


async def test_extend_subscription_default_converts_trial_on_purchase(monkeypatch):
    """Default convert_trial=True (a real tariff purchase) still clears is_trial."""
    from datetime import UTC, datetime, timedelta

    monkeypatch.setattr('app.database.crud.subscription._lock_subscription_row', AsyncMock())
    monkeypatch.setattr('app.database.crud.subscription._housekeep_expired_purchases', AsyncMock())
    monkeypatch.setattr('app.services.grace_access_echo.undo_grace_overlay_echo', AsyncMock(return_value=set()))
    monkeypatch.setattr('app.database.crud.subscription.clear_notifications', AsyncMock())
    monkeypatch.setattr(
        'app.database.crud.tariff.get_tariff_by_id', AsyncMock(return_value=SimpleNamespace(is_daily=False))
    )
    monkeypatch.setattr(
        'app.database.crud.subscription.deactivate_user_trial_subscriptions', AsyncMock(return_value=[])
    )

    db = AsyncMock()
    db.flush = AsyncMock()

    now = datetime.now(UTC)
    sub = SimpleNamespace(
        id=1,
        user_id=7,
        status='trial',
        is_trial=True,
        start_date=now,
        end_date=now + timedelta(days=1),
        tariff_id=1,
        traffic_limit_gb=10,
        traffic_used_gb=0.0,
        device_limit=1,
        connected_squads=[],
        purchased_traffic_gb=0,
        updated_at=now,
    )

    result = await subscription_crud.extend_subscription(db, sub, 14, tariff_id=2, commit=False)

    assert result.is_trial is False  # genuine purchase converts the trial


def _trial_sub(sub_id, user_id, panel_user_id):
    from types import SimpleNamespace

    # После миграции на Remnawave 3.0.0 панельная идентичность — числовой remnawave_id.
    user = SimpleNamespace(id=user_id, remnawave_id=panel_user_id)
    return SimpleNamespace(
        id=sub_id,
        user_id=user_id,
        user=user,
        remnawave_id=panel_user_id,
        subscription_servers=[],
        connected_squads=[],
    )


def _patch_reset_env(monkeypatch, *, subs, is_configured, delete_side_effect=None, delete_mode='delete'):
    from contextlib import asynccontextmanager
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, MagicMock

    # SELECT result -> subs; later delete/update calls ignore the return.
    result_mock = MagicMock()
    result_mock.scalars.return_value.unique.return_value.all.return_value = subs
    db = MagicMock()
    db.execute = AsyncMock(return_value=result_mock)
    db.commit = AsyncMock()
    db.rollback = AsyncMock()

    fake_api = MagicMock()
    fake_api.delete_user = AsyncMock(side_effect=delete_side_effect)

    @asynccontextmanager
    async def fake_get_api_client():
        yield fake_api

    fake_service = SimpleNamespace(is_configured=is_configured, get_api_client=fake_get_api_client)
    monkeypatch.setattr('app.services.subscription_service.SubscriptionService', lambda: fake_service)

    fake_settings = MagicMock()
    fake_settings.is_multi_tariff_enabled.return_value = False  # single-tariff
    # Заглушка настроек — MagicMock: незаданный геттер вернул бы объект-мок, и
    # сравнение с 'delete' молча выбрало бы ветку disable. Режим задаём явно.
    fake_settings.get_remnawave_user_delete_mode.return_value = delete_mode
    monkeypatch.setattr(subscription_crud, 'settings', fake_settings)
    monkeypatch.setattr(subscription_crud, 'decrement_subscription_server_counts', AsyncMock())

    return subscription_crud, db, fake_api


async def test_reset_trials_deletes_panel_first_and_skips_panel_failures(monkeypatch):
    """#630055-trial: панель удаляется ПЕРВОЙ; если удалить в панели не удалось —
    строку в БД не трогаем (иначе orphan + воскрешение синком)."""
    subs = [_trial_sub(1, 11, 9001), _trial_sub(2, 22, 9002)]

    def delete_side_effect(panel_user_id):
        if panel_user_id == 9002:
            raise RuntimeError('panel 500')
        return True

    subscription_crud, db, fake_api = _patch_reset_env(
        monkeypatch, subs=subs, is_configured=True, delete_side_effect=delete_side_effect
    )

    count = await subscription_crud.reset_trials_for_users_without_paid_subscription(db)

    # Панель дёрнули для обоих, по числовому id (не по UUID).
    called = {c.args[0] for c in fake_api.delete_user.await_args_list}
    assert called == {9001, 9002}
    # Сбросили только того, у кого панель реально удалилась.
    assert count == 1
    db.commit.assert_awaited()


async def test_reset_trials_keeps_row_when_panel_id_is_unusable(monkeypatch):
    """Непригодный локальный идентификатор (RemnaWaveInvalidUserIdError) — это битая
    ссылка в БД бота, а НЕ «панель-юзера нет». Строку сносить нельзя: иначе можно
    осиротить живого панельного юзера, которого мы просто не сумели адресовать."""
    from app.external.remnawave_api import RemnaWaveInvalidUserIdError

    subs = [_trial_sub(1, 11, 9001), _trial_sub(2, 22, 9002)]

    def delete_side_effect(panel_user_id):
        if panel_user_id == 9002:
            raise RemnaWaveInvalidUserIdError('Invalid panel user id')
        return True

    subscription_crud, db, fake_api = _patch_reset_env(
        monkeypatch, subs=subs, is_configured=True, delete_side_effect=delete_side_effect
    )

    count = await subscription_crud.reset_trials_for_users_without_paid_subscription(db)

    assert count == 1
    db.commit.assert_awaited()


async def test_reset_trials_disable_mode_keeps_panel_account(monkeypatch):
    """REMNAWAVE_USER_DELETE_MODE=disable: аккаунт в панели отключается, а не удаляется,
    и ссылка на него на пользователе сохраняется — следующая покупка включит тот же."""
    subs = [_trial_sub(1, 11, 9001)]
    subscription_crud, db, fake_api = _patch_reset_env(
        monkeypatch, subs=subs, is_configured=True, delete_mode='disable'
    )
    fake_api.disable_user = AsyncMock(return_value=True)

    count = await subscription_crud.reset_trials_for_users_without_paid_subscription(db)

    assert count == 1
    fake_api.delete_user.assert_not_awaited()
    fake_api.disable_user.assert_awaited_once_with(9001)

    from sqlalchemy.sql.dml import Update

    updates = [call.args[0] for call in db.execute.await_args_list if isinstance(call.args[0], Update)]
    # Единственное обновление User — снятие отметки «триал получен» (это сброс триала).
    assert [{column.name for column in update._values} for update in updates] == [{'trial_used_at'}]


async def test_reset_trials_panel_not_configured_db_only(monkeypatch):
    """Панель не настроена → orphan'ить нечего, чистим только БД, без вызовов панели."""
    subs = [_trial_sub(1, 11, 9001), _trial_sub(2, 22, 9002)]
    subscription_crud, db, fake_api = _patch_reset_env(monkeypatch, subs=subs, is_configured=False)

    count = await subscription_crud.reset_trials_for_users_without_paid_subscription(db)

    fake_api.delete_user.assert_not_awaited()
    assert count == 2
    db.commit.assert_awaited()

    # single-tariff: устаревшая панельная идентичность на User обнуляется, иначе синк
    # по ней воскресит удалённого юзера.
    from sqlalchemy.sql.dml import Update

    updates = [call.args[0] for call in db.execute.await_args_list if isinstance(call.args[0], Update)]
    assert [{column.name for column in update._values} for update in updates] == [
        {'trial_used_at'},
        {'remnawave_id', 'remnawave_uuid'},
    ]


def test_is_trial_already_used_gate():
    """Единый гейт триала (раньше дублировался в 4 местах purchase.py)."""
    from app.database.models import Subscription, SubscriptionStatus, User

    def _user(paid, sub=None):
        u = User(has_had_paid_subscription=paid)
        u.subscriptions = [sub] if sub is not None else []
        return u

    # уже платил → заблокирован
    assert _user(True).is_trial_already_used() is True
    # не платил, нет подписки → можно
    assert _user(False).is_trial_already_used() is False
    # не платил, есть платная активная подписка → заблокирован
    paid_sub = Subscription(status=SubscriptionStatus.ACTIVE.value, is_trial=False)
    assert _user(False, paid_sub).is_trial_already_used() is True
    # не платил, активный триал → заблокирован (второй триал нельзя)
    active_trial = Subscription(status=SubscriptionStatus.TRIAL.value, is_trial=True)
    assert _user(False, active_trial).is_trial_already_used() is True
    # не платил, PENDING-триал (повторная попытка оплаты) → можно
    pending_trial = Subscription(status=SubscriptionStatus.PENDING.value, is_trial=True)
    assert _user(False, pending_trial).is_trial_already_used() is False


def test_subscription_property_ignores_pending_trial_draft():
    """Незавершённый платный триал не должен подставляться как основная подписка.

    Регрессия: после «Назад» с экрана оплаты платного триала в меню оставался
    PENDING-черновик, и подписка выглядела купленной.
    """
    from app.database.models import Subscription, SubscriptionStatus, User

    def _user(*subs):
        u = User(has_had_paid_subscription=False)
        u.subscriptions = list(subs)
        return u

    pending_trial = Subscription(status=SubscriptionStatus.PENDING.value, is_trial=True)
    active = Subscription(status=SubscriptionStatus.ACTIVE.value, is_trial=False)
    expired = Subscription(status=SubscriptionStatus.EXPIRED.value, is_trial=False)

    # предикат
    assert pending_trial.is_pending_trial is True
    assert active.is_pending_trial is False
    # PENDING-триал (не оплачен) как non-trial не считается
    assert Subscription(status=SubscriptionStatus.PENDING.value, is_trial=False).is_pending_trial is False

    # только незавершённый триал → «подписки нет»
    assert _user(pending_trial).subscription is None
    # активная подписка имеет приоритет
    assert _user(active, pending_trial).subscription is active
    # истёкшая подписка (для продления) показывается, черновик триала — нет
    assert _user(pending_trial, expired).subscription is expired


@pytest.fixture(autouse=True)
def no_cispay_binding_in_legacy_unit_scenarios(monkeypatch):
    """These scenarios have no CisPay consent; live-agreement guards use real PostgreSQL tests."""
    from unittest.mock import AsyncMock

    from app.services import cispay_recurrent_guard

    monkeypatch.setattr(cispay_recurrent_guard, 'has_live_cispay', AsyncMock(return_value=False))
    monkeypatch.setattr('app.services.payhot_recurrent_guard.has_live_payhot', AsyncMock(return_value=False))
