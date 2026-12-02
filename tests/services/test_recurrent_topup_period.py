from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.services.recurrent_payment_service import _process_single_subscription


@pytest.mark.asyncio
@pytest.mark.parametrize(('balance', 'existing', 'expected'), [(20000, None, 700), (90000, None, None), (0, 5, None)])
async def test_quarterly_charge_uses_shortfall_once(monkeypatch, balance, existing, expected):
    user = SimpleNamespace(id=1, balance_kopeks=balance, telegram_id=None, email=None)
    tariff = SimpleNamespace(get_shortest_period=lambda: 30, get_available_periods=lambda: [30, 90])
    sub = SimpleNamespace(
        id=3,
        tariff=tariff,
        autopay_period_days=90,
        status='active',
        autopay_days_before=3,
        end_date=datetime.now(UTC) + timedelta(days=2),
    )
    db = AsyncMock()
    db.scalar.return_value = existing
    monkeypatch.setattr('app.services.autopay_guard.lock_autopay_target', AsyncMock(return_value=(user, sub)))
    price = AsyncMock(return_value=SimpleNamespace(final_total=90000))
    monkeypatch.setattr('app.services.pricing_engine.pricing_engine.calculate_renewal_price', price)
    monkeypatch.setattr(
        'app.database.crud.saved_payment_method.get_active_payment_methods_by_user',
        AsyncMock(return_value=[SimpleNamespace(id=4, yookassa_payment_method_id='fixture')]),
    )
    monkeypatch.setattr('app.database.crud.yookassa.create_yookassa_payment', AsyncMock(return_value=True))
    charge = AsyncMock(return_value={'id': 'fixture', 'status': 'pending'})
    service = SimpleNamespace(yookassa_service=SimpleNamespace(configured=True, create_autopayment=charge))
    result = await _process_single_subscription(db, sub, user, None, service, None)
    price.assert_awaited_once_with(db, sub, 90, user=user)
    if expected is None:
        charge.assert_not_awaited()
        assert result == 'skipped'
    else:
        assert charge.await_args.kwargs['amount'] == expected
        assert charge.await_args.kwargs['metadata']['period_days'] == '90'
        assert result == 'created'
