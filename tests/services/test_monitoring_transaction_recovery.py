"""A failed monitoring stage must release its transaction before the next query."""

from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy.exc import OperationalError, PendingRollbackError

from app.services import monitoring_service as monitoring


async def test_autopay_query_failure_does_not_poison_expiry_check(monkeypatch):
    db = MagicMock()
    failed = False

    async def execute(*args, **kwargs):
        nonlocal failed
        failed = True
        raise OperationalError('SELECT', {}, RuntimeError('connection lost'))

    async def rollback():
        nonlocal failed
        failed = False

    async def expired_query(session):
        assert session is db
        if failed:
            raise PendingRollbackError('transaction still invalid')
        return []

    db.execute = AsyncMock(side_effect=execute)
    db.rollback = AsyncMock(side_effect=rollback)
    query = AsyncMock(side_effect=expired_query)
    monkeypatch.setattr(monitoring, 'get_expired_subscriptions', query)
    service = monitoring.MonitoringService()
    await service._process_autopayments(db)
    db.rollback.assert_awaited_once()
    await service._check_expired_subscriptions(db)
    query.assert_awaited_once_with(db)
    db.rollback.assert_awaited_once()


@pytest.mark.parametrize('stage', ['expiry', 'event_log'])
async def test_failed_query_or_commit_rolls_back(monkeypatch, stage):
    db = MagicMock()
    db.rollback = AsyncMock()
    error = OperationalError('SELECT', {}, RuntimeError('connection lost'))
    service = monitoring.MonitoringService()
    if stage == 'expiry':
        monkeypatch.setattr(monitoring, 'get_expired_subscriptions', AsyncMock(side_effect=error))
        await service._check_expired_subscriptions(db)
    else:
        db.commit = AsyncMock(side_effect=error)
        await service._log_monitoring_event(db, 'test', 'test')
    db.rollback.assert_awaited_once()
