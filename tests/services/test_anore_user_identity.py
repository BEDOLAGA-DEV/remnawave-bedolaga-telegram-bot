"""Какой идентификатор покупателя уходит в user_identity Anore.

Провайдер принимает объект ``type`` + ``value`` (telegram_id, email, username,
external_id); на неверную идентичность отвечает HTTP 400. Передаём один
идентификатор, который магазину уже известен, и не передаём то, что покупатель
не подтвердил.
"""

import pytest

from app.database.models import GuestPurchase, User
from app.services.payment.anore import anore_user_identity
from app.services.payment.payer_identity import guest_email_payer_id, guest_payer_id, payer_from_guest


def _user(**values) -> User:
    return User(id=7, **values)


def _purchase(contact_type: str, contact_value: str) -> GuestPurchase:
    return GuestPurchase(token='guest-token', contact_type=contact_type, contact_value=contact_value)


@pytest.mark.parametrize(
    'values,expected',
    [
        ({'telegram_id': 123456789}, {'type': 'telegram_id', 'value': '123456789'}),
        (
            {'telegram_id': 123456789, 'email': 'buyer@example.com', 'email_verified': True, 'username': 'buyer'},
            {'type': 'telegram_id', 'value': '123456789'},
        ),
        ({'email': 'buyer@example.com', 'email_verified': True}, {'type': 'email', 'value': 'buyer@example.com'}),
        ({'email': ' buyer@example.com ', 'email_verified': True}, {'type': 'email', 'value': 'buyer@example.com'}),
        ({'email': 'buyer@example.com', 'email_verified': False}, {'type': 'external_id', 'value': 'user-7'}),
        ({'email': 'user@пример.рф', 'email_verified': True}, {'type': 'external_id', 'value': 'user-7'}),
        ({'email': 'not-an-email', 'email_verified': True}, {'type': 'external_id', 'value': 'user-7'}),
        ({}, {'type': 'external_id', 'value': 'user-7'}),
    ],
)
def test_account_identity(values, expected):
    assert anore_user_identity(_user(**values), None, None) == expected


def test_gift_buyer_account_wins_over_guest_contact():
    payer = _user(telegram_id=123456789)

    identity = anore_user_identity(payer, _purchase('email', 'contact@example.com'), 'guest-token')

    assert identity == {'type': 'telegram_id', 'value': '123456789'}


@pytest.mark.parametrize('contact_value', ['contact@example.com', 'bad address'])
def test_guest_email_contact_is_sent_as_stable_hash_not_as_email(contact_value):
    """Почту гость не подтверждал: в Anore уходит хэш от неё, тот же, что userId в Platega."""
    identity = anore_user_identity(None, _purchase('email', contact_value), 'guest-token')
    next_purchase = anore_user_identity(None, _purchase('email', contact_value), 'another-guest-token')

    assert identity == {'type': 'external_id', 'value': guest_email_payer_id(contact_value)}
    assert next_purchase == identity
    assert (
        identity['value'] == payer_from_guest('guest-token', contact_type='email', contact_value=contact_value).user_id
    )
    assert contact_value.split('@')[0] not in identity['value']


@pytest.mark.parametrize('contact_type,contact_value', [('telegram', '@typed_username'), ('email', '')])
def test_guest_without_email_gets_opaque_purchase_id(contact_type, contact_value):
    identity = anore_user_identity(None, _purchase(contact_type, contact_value), 'guest-token')

    assert identity == {'type': 'external_id', 'value': guest_payer_id('guest-token')}
    assert 'typed_username' not in identity['value']
    assert 'guest-token' not in identity['value']


def test_no_buyer_and_no_purchase_sends_nothing():
    assert anore_user_identity(None, None, None) is None


def test_identity_setting_is_on_by_default_and_listed_with_anore():
    from app.config import Settings
    from app.services.system_settings_service import bot_configuration_service

    assert Settings.model_fields['ANORE_SEND_USER_IDENTITY'].default is True
    bot_configuration_service.initialize_definitions()
    definition = bot_configuration_service.get_definition('ANORE_SEND_USER_IDENTITY')
    assert definition.category_key == 'ANORE'
    assert definition.python_type is bool
    assert 'telegram_id' in bot_configuration_service.get_setting_guidance('ANORE_SEND_USER_IDENTITY')['warning']
