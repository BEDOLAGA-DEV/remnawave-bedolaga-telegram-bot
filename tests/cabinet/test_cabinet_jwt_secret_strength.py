"""CABINET_JWT_SECRET: weak values stop startup, and each purpose gets its own key."""

import ast
import hashlib
import hmac
import time
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from app.cabinet.auth import subkeys
from app.cabinet.routes import media
from app.cabinet.services import email_unsubscribe as unsub
from app.config import settings


ROOT = Path(__file__).resolve().parents[2]
BOT_TOKEN = '123456:masked-test-bot-token-value-for-tests'
STRONG = 's' * 48


@pytest.fixture
def cabinet(monkeypatch):
    monkeypatch.setattr(settings, 'CABINET_ENABLED', True)
    monkeypatch.setattr(settings, 'BOT_TOKEN', BOT_TOKEN)
    return settings


def test_secret_equal_to_bot_token_is_refused(cabinet, monkeypatch):
    monkeypatch.setattr(cabinet, 'CABINET_JWT_SECRET', BOT_TOKEN)
    error = cabinet.get_cabinet_jwt_secret_error()
    assert error and 'BOT_TOKEN' in error


def test_short_secret_is_refused(cabinet, monkeypatch):
    monkeypatch.setattr(cabinet, 'CABINET_JWT_SECRET', 'x' * 31)
    error = cabinet.get_cabinet_jwt_secret_error()
    assert error and '32' in error


def test_short_multibyte_secret_is_measured_in_bytes(cabinet, monkeypatch):
    # 16 characters, 32 bytes in UTF-8: long enough.
    monkeypatch.setattr(cabinet, 'CABINET_JWT_SECRET', 'я' * 16)
    assert cabinet.get_cabinet_jwt_secret_error() is None


def test_strong_secret_passes(cabinet, monkeypatch):
    monkeypatch.setattr(cabinet, 'CABINET_JWT_SECRET', STRONG)
    assert cabinet.get_cabinet_jwt_secret_error() is None


def test_unset_secret_only_warns(cabinet, monkeypatch):
    monkeypatch.setattr(cabinet, 'CABINET_JWT_SECRET', None)
    assert cabinet.get_cabinet_jwt_secret_error() is None
    assert any('CABINET_JWT_SECRET' in message for message in cabinet.collect_insecure_default_warnings())


def test_disabled_cabinet_is_not_checked(monkeypatch):
    monkeypatch.setattr(settings, 'CABINET_ENABLED', False)
    monkeypatch.setattr(settings, 'CABINET_JWT_SECRET', 'short')
    assert settings.get_cabinet_jwt_secret_error() is None


def test_startup_raises_on_the_check():
    """main() turns the check into a startup error, after DB settings are loaded."""
    tree = ast.parse((ROOT / 'main.py').read_text(encoding='utf-8'))
    called = {
        node.func.attr for node in ast.walk(tree) if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
    }
    assert 'get_cabinet_jwt_secret_error' in called


def test_env_example_documents_the_requirement():
    text = (ROOT / '.env.example').read_text(encoding='utf-8')
    block = text[text.index('CABINET_JWT_SECRET') - 400 : text.index('CABINET_JWT_SECRET') + 100]
    assert '32' in block and 'BOT_TOKEN' in block


# --- per-purpose subkeys ---


def test_subkey_is_rfc5869_hkdf():
    expected = HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=subkeys.HKDF_SALT,
        info=b'media',
    ).derive(STRONG.encode())
    assert subkeys.derive_subkey('media', secret=STRONG) == expected


def test_subkeys_differ_per_purpose():
    keys = {subkeys.derive_subkey(purpose, secret=STRONG) for purpose in ('media', 'unsubscribe', 'jwt')}
    assert len(keys) == 3
    assert STRONG.encode() not in keys


def test_media_token_is_not_signed_with_the_raw_secret(monkeypatch):
    monkeypatch.setattr(settings, 'CABINET_JWT_SECRET', STRONG)
    exp = int(time.time()) + 60
    raw = hmac.new(STRONG.encode(), f'file.{exp}'.encode(), hashlib.sha256).hexdigest()
    assert media._media_signature('file', exp, purpose='download') != raw
    assert media._verify_media_token('file', media.make_media_token('file', purpose='download'), purpose='download')


def test_media_token_lives_one_hour():
    assert media._MEDIA_TOKEN_TTL_SECONDS == 3600


def test_unsubscribe_uses_its_subkey_and_keeps_old_links(monkeypatch):
    monkeypatch.setattr(settings, 'CABINET_JWT_SECRET', STRONG)
    token = unsub.build_token(7, 'a@example.com')
    signature = token.split('.')[2]
    assert signature != unsub._sign(7, 'all', 'a@example.com', key=STRONG.encode())
    assert unsub.verify_token(token, 'a@example.com')
    # Links already sent in emails were signed with the raw secret and keep working.
    legacy = f'7.all.{unsub._sign(7, "all", "a@example.com", key=STRONG.encode())}'
    assert unsub.verify_token(legacy, 'a@example.com')
    assert not unsub.verify_token(legacy, 'b@example.com')
