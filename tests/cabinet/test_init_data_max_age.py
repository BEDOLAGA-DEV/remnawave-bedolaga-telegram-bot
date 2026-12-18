"""Telegram initData is a login credential only while it is fresh.

Login and account linking accept initData for one day. The long window that
Telegram Desktop's initData cache needs stays only for the identity
cross-check of an already authenticated session, where stale data can still
reveal a different account but never vouches for the session.
"""

import ast
import hashlib
import hmac
import json
import time
from pathlib import Path
from urllib.parse import urlencode

import pytest

from app.cabinet.auth import telegram_auth
from app.utils.telegram_webapp import TelegramWebAppAuthError, parse_webapp_init_data


ROOT = Path(__file__).resolve().parents[2]
TOKEN = 'masked-test-bot-token'
USER = {'id': 42, 'first_name': 'Test'}


def _signed(payload: dict[str, str]) -> str:
    payload = dict(payload)
    secret = hmac.new(b'WebAppData', TOKEN.encode(), hashlib.sha256).digest()
    data = '\n'.join(f'{key}={value}' for key, value in sorted(payload.items()))
    payload['hash'] = hmac.new(secret, data.encode(), hashlib.sha256).hexdigest()
    return urlencode(payload)


def _signed_with_age(age: int) -> str:
    return _signed({'auth_date': str(int(time.time()) - age), 'user': json.dumps(USER)})


def _init_data_calls(path: Path) -> list[ast.Call]:
    tree = ast.parse(path.read_text(encoding='utf-8'))
    return [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == 'validate_telegram_init_data'
    ]


def _max_age_name(call: ast.Call) -> str | None:
    for keyword in call.keywords:
        if keyword.arg == 'max_age_seconds' and isinstance(keyword.value, ast.Name):
            return keyword.value.id
    return None


def test_login_window_is_one_day():
    assert telegram_auth.LOGIN_INIT_DATA_MAX_AGE_SECONDS == 86400


@pytest.mark.parametrize('relative', ['app/cabinet/routes/auth.py', 'app/cabinet/routes/account_linking.py'])
def test_login_and_linking_use_the_login_window(relative):
    calls = _init_data_calls(ROOT / relative)
    assert calls, relative
    assert {_max_age_name(call) for call in calls} == {'LOGIN_INIT_DATA_MAX_AGE_SECONDS'}


@pytest.mark.parametrize('relative', ['app/cabinet/dependencies.py', 'app/cabinet/routes/support_ws.py'])
def test_identity_cross_check_keeps_the_long_window(relative):
    calls = _init_data_calls(ROOT / relative)
    assert calls, relative
    assert {_max_age_name(call) for call in calls} == {'IDENTITY_CHECK_INIT_DATA_MAX_AGE_SECONDS'}


def test_two_day_old_init_data_no_longer_logs_in(monkeypatch):
    monkeypatch.setattr(telegram_auth.settings, 'BOT_TOKEN', TOKEN)
    stale = _signed_with_age(2 * 86400)
    assert (
        telegram_auth.validate_telegram_init_data(stale, max_age_seconds=telegram_auth.LOGIN_INIT_DATA_MAX_AGE_SECONDS)
        is None
    )
    # The same value still identifies the Telegram account for the cross-check.
    assert (
        telegram_auth.validate_telegram_init_data(
            stale, max_age_seconds=telegram_auth.IDENTITY_CHECK_INIT_DATA_MAX_AGE_SECONDS
        )
        == USER
    )


@pytest.mark.parametrize(
    'age,fresh',
    [(0, True), (86400 - 60, True), (86400 + 60, False), (30 * 86400, False)],
)
def test_freshness_helper(age, fresh):
    assert telegram_auth.init_data_is_fresh(_signed_with_age(age)) is fresh


def test_freshness_helper_rejects_garbage():
    assert telegram_auth.init_data_is_fresh('') is False
    assert telegram_auth.init_data_is_fresh('auth_date=abc') is False
    assert telegram_auth.init_data_is_fresh('user=1') is False


# --- Mini App (/miniapp) validator ---


def test_miniapp_requires_auth_date():
    with pytest.raises(TelegramWebAppAuthError):
        parse_webapp_init_data(_signed({'user': json.dumps(USER)}), TOKEN)


def test_miniapp_rejects_future_auth_date():
    future = _signed({'auth_date': str(int(time.time()) + 3600), 'user': json.dumps(USER)})
    with pytest.raises(TelegramWebAppAuthError):
        parse_webapp_init_data(future, TOKEN)


def test_miniapp_tolerates_small_clock_skew():
    skewed = _signed({'auth_date': str(int(time.time()) + 60), 'user': json.dumps(USER)})
    assert parse_webapp_init_data(skewed, TOKEN)['user'] == USER


def test_miniapp_accepts_fresh_init_data():
    assert parse_webapp_init_data(_signed_with_age(10), TOKEN)['user'] == USER


def test_miniapp_rejects_day_old_init_data():
    with pytest.raises(TelegramWebAppAuthError):
        parse_webapp_init_data(_signed_with_age(86400 + 60), TOKEN)
