"""Права на запуск рассылки и на админские ручки Apple IAP.

* POST /cabinet/admin/broadcasts сразу запускает рассылку, поэтому кроме
  broadcasts:create требует broadcasts:send — как и /send.
* Поиск по журналу Apple IAP и сверка с Apple были доступны любой роли
  персонала; теперь нужны payments:read и payments:edit.
"""

from __future__ import annotations

import inspect

from app.cabinet import apple_iap
from app.cabinet.routes import admin_broadcasts


def _required(endpoint, parameter: str) -> set[str]:
    dependency = inspect.signature(endpoint).parameters[parameter].default.dependency
    return set(inspect.getclosurevars(dependency).nonlocals['permissions'])


def test_immediate_broadcast_requires_send_permission():
    assert _required(admin_broadcasts.create_broadcast, 'admin') == {'broadcasts:create', 'broadcasts:send'}


def test_apple_iap_ledger_search_requires_payments_read():
    assert _required(apple_iap.search_apple_iap_transactions, 'user') == {'payments:read'}


def test_apple_iap_reconcile_requires_payments_edit():
    assert _required(apple_iap.reconcile_apple_iap_transactions, 'user') == {'payments:edit'}
