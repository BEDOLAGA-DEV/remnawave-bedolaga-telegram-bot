"""Фикстуры сценариев E2E. Без поднятого стенда (`make e2e-up`) весь набор пропускается.

Набор лежит вне `tests/` и помечен маркером `e2e`: обычный `pytest` и CI его не собирают.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pytest

from e2e.tests.support import Stand, expect


STAND_FILE = Path(os.environ.get('E2E_STAND_FILE', Path(__file__).resolve().parents[1] / '.run' / 'stand.json'))


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    here = Path(__file__).resolve().parent
    for item in items:
        if here in Path(str(item.fspath)).resolve().parents:
            item.add_marker(pytest.mark.e2e)


@pytest.fixture(scope='session')
def stand() -> Stand:
    if not STAND_FILE.is_file():
        pytest.skip('стенд E2E не поднят (make e2e-up)')
    return Stand(json.loads(STAND_FILE.read_text(encoding='utf-8')))


@pytest.fixture(scope='session')
def catalog(stand: Stand) -> dict[str, Any]:
    """Серверы из панели и тестовый тариф — один раз на прогон."""
    admin = stand.admin()
    expect(admin.post('/admin/servers/sync'))
    servers = expect(admin.get('/admin/servers'))['servers']
    assert servers, 'синхронизация не принесла ни одного сквада из панели'
    server = servers[0]
    if not server['is_available']:
        expect(admin.post(f'/admin/servers/{server["id"]}/toggle'))
    if not server.get('is_trial_eligible'):
        expect(admin.post(f'/admin/servers/{server["id"]}/trial'))

    tariff = expect(
        admin.post(
            '/admin/tariffs',
            {
                'name': 'E2E Standard',
                'is_active': True,
                'traffic_limit_gb': 50,
                'device_limit': 2,
                'tier_level': 1,
                'period_prices': [{'days': 30, 'price_kopeks': 10000}, {'days': 90, 'price_kopeks': 27000}],
                'allowed_squads': [server['squad_uuid']],
                'traffic_topup_enabled': True,
                'traffic_topup_packages': {'10': 5000},
                'max_topup_traffic_gb': 0,
                'device_price_kopeks': 5000,
                'max_device_limit': 5,
                'traffic_reset_mode': 'MONTH',
                'promo_group_ids': [],
                'is_daily': False,
            },
        ),
        200,
        201,
    )
    return {'server': server, 'squad_uuid': server['squad_uuid'], 'tariff': tariff}


@pytest.fixture
def cabinet_user(stand: Stand, catalog: dict[str, Any]):
    """Новый пользователь кабинета (email), уже вошедший."""
    client = stand.cabinet()
    client.register_email()
    return client
