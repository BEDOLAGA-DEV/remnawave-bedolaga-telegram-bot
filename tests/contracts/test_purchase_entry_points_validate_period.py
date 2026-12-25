"""Сторож: каждая точка покупки и продления тарифа проверяет период общим правилом.

Периоды тарифа проверялись в трёх копиях (кабинет, Mini App, бот), и копии
разошлись: в Mini App проверки не было вовсе, и период без цены продавался за 0.
Правило теперь одно — ``app/services/tariff_period_validation.py``. Сторож по AST
требует, чтобы каждая перечисленная точка входа звала функции этого модуля.
"""

from __future__ import annotations

import ast
import pathlib

import pytest


ROOT = pathlib.Path(__file__).resolve().parents[2]

#: Точка входа → функции общего правила, которые она обязана вызвать.
ENTRY_POINTS: dict[tuple[str, str], set[str]] = {
    ('app/cabinet/routes/subscription_modules/purchase.py', 'purchase_tariff'): {
        'resolve_tariff_purchase_period',
        'ensure_tariff_total_payable',
    },
    ('app/cabinet/routes/subscription_modules/renewal.py', 'get_renewal_options'): {
        'get_subscription_renewal_periods',
    },
    ('app/cabinet/routes/subscription_modules/renewal.py', 'renew_subscription'): {
        'validate_subscription_renewal_period',
        'ensure_tariff_total_payable',
    },
    ('app/services/tariff_purchase_quote.py', 'calculate_purchase_quote'): {
        'is_tariff_period_offered',
    },
    ('app/services/gift_purchase_service.py', 'list_gift_offers'): {
        'is_tariff_period_offered',
    },
    ('app/services/gift_purchase_service.py', 'quote_gift_purchase'): {
        'is_tariff_period_offered',
    },
    ('app/services/gift_purchase_service.py', 'purchase_gift_from_balance'): {
        'is_tariff_period_offered',
    },
    ('app/webapi/routes/miniapp.py', 'purchase_tariff_endpoint'): {
        'resolve_tariff_purchase_period',
        'ensure_tariff_total_payable',
    },
    ('app/webapi/routes/miniapp.py', '_prepare_subscription_renewal_options'): {
        'get_subscription_renewal_periods',
        'ensure_tariff_total_payable',
    },
    ('app/webapi/routes/miniapp.py', 'submit_subscription_renewal_endpoint'): {
        'validate_subscription_renewal_period',
        'ensure_tariff_total_payable',
    },
}


def _function(path: str, name: str) -> ast.AsyncFunctionDef | ast.FunctionDef:
    tree = ast.parse((ROOT / path).read_text(encoding='utf-8'))
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) and node.name == name:
            return node
    raise AssertionError(f'{path}::{name} not found — update ENTRY_POINTS')


def _called_names(node: ast.AST) -> set[str]:
    names: set[str] = set()
    for child in ast.walk(node):
        if isinstance(child, ast.Call):
            func = child.func
            if isinstance(func, ast.Name):
                names.add(func.id)
            elif isinstance(func, ast.Attribute):
                names.add(func.attr)
    return names


@pytest.mark.parametrize(('path', 'name'), sorted(ENTRY_POINTS), ids=lambda value: str(value))
def test_purchase_entry_point_calls_period_validator(path: str, name: str) -> None:
    required = ENTRY_POINTS[(path, name)]
    missing = required - _called_names(_function(path, name))
    assert not missing, f'{path}::{name} must call {sorted(missing)} from tariff_period_validation'


def test_pricing_engine_refuses_unknown_tariff_periods() -> None:
    """Последний рубеж: сам PricingEngine не превращает неизвестный период в 0."""
    core = _function('app/services/pricing_engine.py', '_calculate_tariff_core')
    raised = {
        child.exc.func.id
        for child in ast.walk(core)
        if isinstance(child, ast.Raise) and isinstance(child.exc, ast.Call) and isinstance(child.exc.func, ast.Name)
    }
    assert 'TariffPeriodError' in raised
