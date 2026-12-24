"""Решения владельца без базы: окна выключения, метод лендинга, Tribute, XLSX-адреса, колесо."""

from __future__ import annotations

import inspect
from datetime import UTC, datetime, timedelta

import pytest

from app.services.raffle.classifier import in_accrual_gap, is_reissued_credit, transaction_is_candidate


NOW = datetime(2030, 1, 10, tzinfo=UTC)


def test_gap_parsing_skips_garbage():
    gap = [[NOW.isoformat(), (NOW + timedelta(days=1)).isoformat()], ['bad'], None]
    assert in_accrual_gap(gap, NOW + timedelta(hours=1))
    assert not in_accrual_gap(gap, NOW + timedelta(days=1))
    assert not in_accrual_gap(None, NOW)


@pytest.mark.parametrize(
    ('raw', 'expected'),
    [
        ('yookassa_sbp', 'yookassa'),
        ('kassa_ai', 'kassa_ai'),
        ('kassa_ai_card', 'kassa_ai'),
        ('payhot_sbp_qr', 'payhot'),  # два суффикса раньше превращались в «баланс»
        ('anore_yoomoney', 'anore'),
        ('telegram_stars', 'telegram_stars'),
        ('balance', 'balance'),
        ('balance_x', 'balance_x'),  # баланс по префиксу не подбирается
        ('manual_x', 'manual_x'),
        ('platega_recurrent_x', 'platega'),
        ('unknown_gateway', 'unknown_gateway'),
    ],
)
def test_landing_method_resolver_keeps_gateway(raw, expected):
    from app.services.guest_purchase_service import _resolve_base_payment_method

    assert _resolve_base_payment_method(raw) == expected


def test_landing_sub_option_is_stored_as_provider_payment():
    from app.database.models import PaymentMethod
    from app.services.guest_purchase_service import _resolve_payment_method

    assert _resolve_payment_method('payhot_sbp_qr') is PaymentMethod.PAYHOT
    assert _resolve_payment_method('nonexistent') is None


async def _tribute(event_name: str, period: str) -> dict:
    from app.external.tribute import TributeService

    return await TributeService().process_webhook(
        {
            'name': event_name,
            'created_at': '2030-01-10T10:00:00Z',
            'sent_at': '2030-01-10T10:00:01Z',
            'payload': {
                'donation_request_id': 7,
                'donation_name': 'Support',
                'period': period,
                'amount': 50000,
                'currency': 'rub',
                'anonymously': False,
                'web_app_link': 'https://t.me/tribute/app',
                'telegram_user_id': 555,
            },
        }
    )


async def test_tribute_recurrent_donation_is_flagged():
    """wiki.tribute.tg: автосписание — отдельное событие recurrent_donation (period monthly/quarterly/yearly)."""
    one_off = await _tribute('new_donation', 'once')
    recurring = await _tribute('recurrent_donation', 'monthly')
    assert one_off['status'] == recurring['status'] == 'paid'
    assert one_off['recurrent'] is False and recurring['recurrent'] is True


def test_tribute_recurrent_description_matches_classifier():
    from app.services.raffle import classifier
    from app.services.tribute_service import TRIBUTE_RECURRENT_DESCRIPTION_PREFIX

    assert classifier.TRIBUTE_RECURRENT_DESCRIPTION_PREFIX == TRIBUTE_RECURRENT_DESCRIPTION_PREFIX


def test_apple_reissued_credit_is_not_a_payment():
    base = {
        'type': 'deposit',
        'is_completed': True,
        'amount_kopeks': 100,
        'disputed_at': None,
        'completed_at': NOW,
        'created_at': NOW,
    }
    from types import SimpleNamespace

    reversal = SimpleNamespace(payment_method='apple_iap', external_id=None, **base)
    purchase = SimpleNamespace(payment_method='apple_iap', external_id='apple-1', **base)
    assert is_reissued_credit(reversal) and not transaction_is_candidate(reversal)
    assert transaction_is_candidate(purchase)


def test_stars_wheel_spin_never_writes_a_ticket_eligible_row():
    """Решение владельца: спины колеса за Stars билетов не дают — строки оплаты нет, возврат — REFUND."""
    from app.handlers import stars_payments

    source = inspect.getsource(stars_payments._handle_wheel_spin_payment)
    assert 'create_transaction' not in source
    assert 'TransactionType.DEPOSIT' not in source and 'TransactionType.SUBSCRIPTION_PAYMENT' not in source


def test_reconcile_lookback_covers_period_and_is_bounded():
    from app.services.raffle.accrual import reconcile_created_lookback

    assert reconcile_created_lookback(NOW, NOW + timedelta(days=1)) == timedelta(days=3)
    assert reconcile_created_lookback(NOW, NOW + timedelta(days=30)) == timedelta(days=30)
    assert reconcile_created_lookback(NOW, NOW + timedelta(days=365)) == timedelta(days=90)


@pytest.mark.parametrize(
    ('module', 'constant'),
    [
        ('app.services.payment.platega', 'PLATEGA_FIRST_CHARGE_DESCRIPTION'),
        ('app.services.payment.lava', 'LAVA_FIRST_CHARGE_DESCRIPTION'),
        ('app.services.payment.cashera', 'CASHERA_FIRST_CHARGE_DESCRIPTION_PREFIX'),
        ('app.services.cispay_recurrent_service', 'CISPAY_FIRST_CHARGE_DESCRIPTION'),
    ],
)
def test_first_subscription_charge_is_marked_by_provider_code(module, constant):
    """Первое списание подписки (подтверждает пользователь) пишется отдельным описанием."""
    import importlib

    source = inspect.getsource(importlib.import_module(module))
    assert 'is_first_charge' in source and constant in source


def test_yookassa_recurrent_topup_description_is_set_from_metadata():
    from app.services.payment import yookassa

    source = inspect.getsource(yookassa)
    assert 'YOOKASSA_RECURRENT_DESCRIPTION_PREFIX}{payment_description}' in source
    assert "is_recurrent_topup = payment_metadata.get('purpose') == 'recurrent_topup'" in source
