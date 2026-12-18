from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from app.cabinet.routes import balance
from app.cabinet.schemas.balance import PaymentMethodResponse, SavedCardTopUpRequest, TopUpRequest
from app.config import settings
from app.services.payment_service import PaymentService


@pytest.fixture
def checkout(monkeypatch):
    user = SimpleNamespace(id=40, email='buyer@example.test', email_verified=False, telegram_id=None, username=None)
    method = PaymentMethodResponse(
        id='yookassa', name='YooKassa', min_amount_kopeks=100, max_amount_kopeks=1000000, options=[{'id': 'card'}]
    )
    lookup = AsyncMock(
        return_value=[SimpleNamespace(id=21, method_type='bank_card', yookassa_payment_method_id='fixture-card')]
    )
    provider = AsyncMock(
        return_value={'id': 'fixture-payment', 'status': 'pending', 'amount_value': 631.0, 'amount_currency': 'RUB'}
    )
    service = PaymentService.__new__(PaymentService)
    service.yookassa_service = SimpleNamespace(create_autopayment=provider)
    insert = AsyncMock(return_value=SimpleNamespace(id=50, created_at=datetime.now(UTC)))
    monkeypatch.setattr('app.services.payment_service.create_yookassa_payment', insert)
    monkeypatch.setattr(balance, 'PaymentService', lambda: service)
    monkeypatch.setattr(balance, 'get_payment_methods', AsyncMock(return_value=[method]))
    monkeypatch.setattr(balance, 'get_active_payment_methods_by_user', lookup)
    monkeypatch.setattr(settings, 'YOOKASSA_RECURRENT_ENABLED', True)
    monkeypatch.setattr(settings, 'CABINET_URL', 'https://cabinet.example.test')
    request = SavedCardTopUpRequest(
        amount_kopeks=63100,
        payment_method='yookassa',
        payment_option='saved_card',
        saved_card_id=21,
        checkout_id=uuid4(),
    )
    return user, request, method, lookup, provider, insert


@pytest.mark.asyncio
async def test_selected_card_and_retry(checkout):
    user, request, _, lookup, provider, insert = checkout
    provider.return_value['status'] = 'succeeded'
    first = await balance.create_saved_card_topup(request, user, None)
    second = await balance.create_saved_card_topup(request, user, None)
    lookup.assert_awaited_with(None, user.id)
    assert first.payment_id == second.payment_id == '50'
    assert first.payment_url == 'https://cabinet.example.test/balance/top-up/result?method=yookassa'
    first_call, retry = provider.await_args_list
    assert retry == first_call
    assert first_call.kwargs['payment_method_id'] == 'fixture-card'
    assert first_call.kwargs['idempotence_key']
    assert first_call.kwargs['amount'] == 631
    assert insert.await_args.kwargs['status'] == 'pending'
    assert insert.await_args.kwargs['user_id'] == user.id
    assert insert.await_args.kwargs['metadata_json']['type'] == 'balance_topup'


@pytest.mark.asyncio
@pytest.mark.parametrize('case', ['unavailable_card', 'other_type', 'disabled', 'sbp_only', 'restricted', 'amount'])
async def test_unavailable_payment_not_submitted(checkout, monkeypatch, case):
    user, request, method, lookup, provider, insert = checkout
    if case == 'unavailable_card':
        lookup.return_value = []
    elif case == 'other_type':
        lookup.return_value[0].method_type = 'b2b_sberbank'
    elif case == 'disabled':
        monkeypatch.setattr(settings, 'YOOKASSA_RECURRENT_ENABLED', False)
    elif case == 'sbp_only':
        method.options = [{'id': 'sbp'}]
    elif case == 'restricted':
        user.restriction_topup = True
    else:
        request.amount_kopeks = 1

    with pytest.raises(HTTPException) as exc:
        await balance.create_saved_card_topup(request, user, None)
    assert exc.value.status_code in {400, 403, 404}
    provider.assert_not_awaited()
    insert.assert_not_awaited()


@pytest.mark.parametrize(
    'changes', [{'saved_card_id': -1}, {'checkout_id': None}, {'payment_method': 'cispay'}, {'payment_option': 'sbp'}]
)
def test_saved_card_request_validated(checkout, changes):
    _, request, *_ = checkout
    with pytest.raises(ValidationError):
        TopUpRequest.model_validate(request.model_dump() | changes)


@pytest.mark.asyncio
@pytest.mark.parametrize('kind', ['bank_card', 'sbp', 'sberbank', 'alfa_pay', 'tinkoff_bank', 'yoo_money'])
async def test_saved_payment_types(checkout, kind):
    user, request, method, lookup, provider, _ = checkout
    method.options = [{'id': 'sbp' if kind == 'sbp' else 'card'}]
    lookup.return_value[0].method_type = kind
    await balance.create_saved_card_topup(request, user, None)
    assert provider.await_args.kwargs['payment_method_id'] == 'fixture-card'


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('channels', 'expected_type', 'option'),
    [
        (['card', 'sbp'], None, 'link_method'),
        (['card'], 'bank_card', 'link_method'),
        (['sbp'], 'sbp', 'link_method'),
    ],
)
async def test_linking_uses_hosted_page(checkout, monkeypatch, channels, expected_type, option):
    user, _, method, _, provider, _ = checkout
    method.options = [{'id': item} for item in [*channels, 'link_method']]
    create = AsyncMock(return_value={'confirmation_url': 'https://example.test/confirm', 'local_payment_id': 9})
    monkeypatch.setattr(balance, 'PaymentService', lambda: SimpleNamespace(create_yookassa_payment=create))
    request = TopUpRequest(payment_method='yookassa', amount_kopeks=10000, payment_option=option)
    result = await balance.create_topup(request, user, None)
    assert result.payment_url == 'https://example.test/confirm'
    assert create.await_args.kwargs['link_type'] == expected_type
    assert create.await_args.kwargs['save_method'] is True
    provider.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('option', ['card', 'sbp'])
async def test_plain_card_and_sbp_do_not_force_saving(checkout, monkeypatch, option):
    """Сохранение способа навязывается только при явном link_method."""
    user, _, method, _, _, _ = checkout
    method.options = [{'id': 'card'}, {'id': 'sbp'}, {'id': 'link_method'}]
    result = {'confirmation_url': 'https://example.test/confirm', 'local_payment_id': 9}
    create = AsyncMock(return_value=result)
    create_sbp = AsyncMock(return_value=result)
    service = SimpleNamespace(create_yookassa_payment=create, create_yookassa_sbp_payment=create_sbp)
    monkeypatch.setattr(balance, 'PaymentService', lambda: service)
    request = TopUpRequest(payment_method='yookassa', amount_kopeks=10000, payment_option=option)
    await balance.create_topup(request, user, None)
    if option == 'sbp':
        create.assert_not_awaited()
        create_sbp.assert_awaited_once()
        call = create_sbp.await_args
    else:
        create_sbp.assert_not_awaited()
        call = create.await_args
    assert 'save_method' not in call.kwargs
    assert 'link_type' not in call.kwargs
    # «Карта» открывает общую форму ЮKassa, как в боте: SberPay, T-Pay и ЮMoney остаются доступны.
    assert 'bank_card_only' not in call.kwargs


@pytest.mark.asyncio
async def test_idempotence_key_binds_card_and_amount(checkout, monkeypatch):
    user, request, method, lookup, provider, _ = checkout
    lookup.return_value.append(SimpleNamespace(id=22, method_type='bank_card', yookassa_payment_method_id='other'))

    async def charge(**kwargs):
        return {
            'id': 'fixture-payment',
            'status': 'pending',
            'amount_value': kwargs['amount'],
            'amount_currency': 'RUB',
        }

    provider.side_effect = charge
    await balance.create_saved_card_topup(request, user, None)
    await balance.create_saved_card_topup(request, user, None)
    await balance.create_saved_card_topup(request.model_copy(update={'amount_kopeks': 70000}), user, None)
    await balance.create_saved_card_topup(request.model_copy(update={'saved_card_id': 22}), user, None)
    keys = [call.kwargs['idempotence_key'] for call in provider.await_args_list]
    assert keys[0] == keys[1]
    assert len({keys[0], keys[2], keys[3]}) == 3


@pytest.mark.asyncio
@pytest.mark.parametrize(('amount_value', 'currency'), [(700.0, 'RUB'), (631.0, 'USD'), (None, 'RUB')])
async def test_provider_amount_mismatch_is_not_recorded(checkout, amount_value, currency):
    user, request, _, _, provider, insert = checkout
    provider.return_value = {
        'id': 'fixture-payment',
        'status': 'pending',
        'amount_value': amount_value,
        'amount_currency': currency,
    }
    with pytest.raises(HTTPException) as exc:
        await balance.create_saved_card_topup(request, user, None)
    assert exc.value.status_code == 500
    insert.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('verified', [False, True])
async def test_receipt_email_only_when_verified(checkout, monkeypatch, verified):
    user, request, method, _, provider, _ = checkout
    user.email_verified = verified
    expected = 'buyer@example.test' if verified else None
    await balance.create_saved_card_topup(request, user, None)
    assert provider.await_args.kwargs['receipt_email'] == expected

    method.options = [{'id': 'card'}, {'id': 'link_method'}]
    create = AsyncMock(return_value={'confirmation_url': 'https://example.test/confirm', 'local_payment_id': 9})
    monkeypatch.setattr(balance, 'PaymentService', lambda: SimpleNamespace(create_yookassa_payment=create))
    link = TopUpRequest(payment_method='yookassa', amount_kopeks=10000, payment_option='link_method')
    await balance.create_topup(link, user, None)
    assert create.await_args.kwargs['receipt_email'] == expected
