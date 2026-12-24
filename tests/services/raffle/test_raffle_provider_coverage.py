"""Билеты за деньги, принятые любым провайдером (решение владельца №1): хуки во всех путях.

Аудит 24.12: быстрый путь — ``create_transaction(commit=True)`` и
``emit_transaction_side_effects``; сверка ``reconcile_raffle`` догоняет остальное.
Здесь закреплены пути, которые раньше шли только через сверку.
"""

from __future__ import annotations

import ast
import inspect
from pathlib import Path

import pytest

from app.database.crud.transaction import REAL_PAYMENT_METHODS
from app.database.models import PaymentMethod


ROOT = Path(__file__).resolve().parents[3]


def _calls_inside_gift_branch(path: str, function: str) -> set[str]:
    """Имена вызовов внутри ``if purchase.is_gift:`` функции ``function``."""
    tree = ast.parse((ROOT / path).read_text(encoding='utf-8'))
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.AsyncFunctionDef | ast.FunctionDef) and node.name == function:
            for branch in ast.walk(node):
                if (
                    isinstance(branch, ast.If)
                    and isinstance(branch.test, ast.Attribute)
                    and branch.test.attr == 'is_gift'
                ):
                    for call in ast.walk(ast.Module(body=branch.body, type_ignores=[])):
                        if isinstance(call, ast.Call) and isinstance(call.func, ast.Name):
                            names.add(call.func.id)
    return names


@pytest.mark.parametrize(
    ('path', 'function'),
    [
        ('app/services/payment/cispay.py', '_after_cispay_payment'),
        ('app/services/payment/anore.py', '_after_anore_payment'),
        ('app/services/payment/payhot_fulfillment.py', 'fulfill_payhot_payment'),
    ],
)
def test_inline_paid_gifts_notify_raffles(path, function):
    """CisPay, Anore и HOT Pay помечают подарок оплаченным сами, мимо ``common.py``."""
    assert 'notify_guest_gift' in _calls_inside_gift_branch(path, function)


def test_yookassa_direct_subscription_notifies_raffles():
    """Прямая покупка подписки/триала YooKassa идёт без emit — хук вызывается отдельно."""
    from app.services.payment import yookassa

    source = inspect.getsource(yookassa)
    hook = source.index('notify_real_payment(transaction)')
    guard = source.rindex('transaction.type == TransactionType.SUBSCRIPTION_PAYMENT.value', 0, hook)
    assert hook - guard < 400


def test_every_gateway_method_counts_as_real_money():
    """Новый шлюз в enum автоматически попадает в розыгрыши (кроме ручных и баланса)."""
    gateways = {m.value for m in PaymentMethod} - {'manual', 'balance'}
    assert gateways <= set(REAL_PAYMENT_METHODS)
    assert not {'manual', 'balance'} & set(REAL_PAYMENT_METHODS)
