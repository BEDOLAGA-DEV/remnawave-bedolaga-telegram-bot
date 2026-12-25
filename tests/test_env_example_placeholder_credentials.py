""".env.example не поставляет «настроенных» заглушек вместо кредов провайдеров.

В примере стоял токен CryptoBot вида 123456789:AA…: непустой, значит «настроено».
Вебхук монтировался, а HMAC выводился из опубликованного в репозитории токена —
подпись подделал бы кто угодно; к тому же ключ в .env блокировал ввод настоящего
токена из админки. Теперь заглушки закомментированы и не считаются кредами.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from app.config import _credentials_present, settings


ENV_EXAMPLE = Path(__file__).resolve().parents[1] / '.env.example'
EXAMPLE_CRYPTOBOT_TOKEN = '123456789:AAzQcZWQqQAbsfgPnOLr4FHC8Doa4L7KryC'


@pytest.mark.parametrize(
    'value',
    [EXAMPLE_CRYPTOBOT_TOKEN, 'your_webhook_secret_here', 'your_api_key_here', '<ID магазина>', '  <token>  '],
)
def test_placeholder_is_not_a_credential(value: str) -> None:
    assert _credentials_present(value) is False


def test_real_values_are_credentials() -> None:
    assert _credentials_present('4567:AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsaw', 42) is True


def test_example_cryptobot_token_does_not_mount_the_webhook(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, 'CRYPTOBOT_API_TOKEN', EXAMPLE_CRYPTOBOT_TOKEN, raising=False)

    assert settings.is_cryptobot_configured() is False


def test_env_example_ships_no_active_credential_placeholders() -> None:
    active = {}
    for line in ENV_EXAMPLE.read_text(encoding='utf-8').splitlines():
        match = re.match(r'^([A-Z0-9_]+)=(.*)$', line.strip())
        if match:
            active[match[1]] = match[2].split('#', 1)[0].strip()

    for key in ('CRYPTOBOT_API_TOKEN', 'CRYPTOBOT_WEBHOOK_SECRET', 'MULENPAY_SHOP_ID'):
        assert key not in active, f'{key} должен быть закомментирован в .env.example'

    credential_key = re.compile(r'(TOKEN|SECRET|API_KEY|SHOP_ID|MERCHANT_ID|PUBLIC_ID|PASSWORD)$')
    payment_keys = {key: value for key, value in active.items() if credential_key.search(key) and value}
    for key, value in payment_keys.items():
        assert _credentials_present(value.strip('"\'')) or key in {
            'POSTGRES_PASSWORD',
            'REMNAWAVE_API_KEY',
        }, f'{key}: заглушка {value!r} выглядит как настроенный ключ'
