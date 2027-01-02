import os

import pytest

from app.config import Settings, settings
from app.services.backup_s3_config import DeliveryResult, load_s3_targets
from app.services.system_settings_service import BotConfigurationService


@pytest.fixture(autouse=True)
def isolated_s3(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    for key in tuple(os.environ):
        if key.upper().startswith('BACKUP_S3_'):
            monkeypatch.delenv(key)
    monkeypatch.setattr(settings, 'BACKUP_S3_ENABLED', True)


def configure(monkeypatch, number=1):
    prefix = 'BACKUP_S3_' if number == 1 else f'BACKUP_S3_{number}_'
    monkeypatch.setenv(prefix + 'BUCKET', f'test-bucket-{number}')
    monkeypatch.setenv(prefix + 'ACCESS_KEY', f'fixture-access-{number}')
    monkeypatch.setenv(prefix + 'SECRET_KEY', f'fixture-secret-{number}')


def test_disabled_by_default_and_skips_invalid_count(monkeypatch):
    assert Settings().BACKUP_S3_ENABLED is False
    monkeypatch.setattr(settings, 'BACKUP_S3_ENABLED', False)
    monkeypatch.setenv('BACKUP_S3_COUNT', 'invalid')
    assert load_s3_targets() == ([], [])


def test_defaults_and_no_export(monkeypatch):
    configure(monkeypatch)
    monkeypatch.setenv('BACKUP_S3_ENABLED', 'true')
    current = Settings()
    assert current.BACKUP_S3_ENABLED is True
    targets, errors = load_s3_targets()
    assert not errors
    (target,) = targets
    assert (target.name, target.region, target.endpoint) == ('S3 #1', 'us-east-1', None)
    assert (target.prefix, target.retain_unit, target.retain_days, target.limit_gb) == ('bedolaga', 'days', 30, 0)
    assert (target.access_key.get_secret_value(), target.secret_key.get_secret_value()) == (
        'fixture-access-1',
        'fixture-secret-1',
    )
    assert {'access_key', 'secret_key'}.isdisjoint(target.model_dump())
    for secret in ('fixture-access-1', 'fixture-secret-1'):
        assert secret not in repr(target)
        assert secret not in current.model_dump_json()

    # Экспорт админки перебирает те же определения, что и редактор настроек.
    exported = {
        item.key
        for category, _, _ in BotConfigurationService.get_categories()
        for item in BotConfigurationService.get_settings_for_category(category)
    }
    assert not any(key.startswith('BACKUP_S3_') for key in exported)
    assert 'BACKUP_SEND_ENABLED' in exported
    for key in ('BACKUP_S3_ENABLED', 'BACKUP_S3_ACCESS_KEY', 'BACKUP_S3_2_SECRET_KEY'):
        with pytest.raises(KeyError):
            BotConfigurationService.get_definition(key)


@pytest.mark.parametrize(
    ('name', 'expected_name'),
    [
        (None, 'S3 #2'),
        ('', 'S3 #2'),
        ('A' * 64, 'A' * 64),
        ('A' * 65, 'S3 #2'),
        ('Primary\nSecond', 'S3 #2'),
    ],
)
def test_dotenv_overrides_and_independent_targets(monkeypatch, tmp_path, name, expected_name):
    name_line = f'BACKUP_S3_2_NAME="{name}"\n' if name is not None else ''
    (tmp_path / '.env').write_text(
        'BACKUP_S3_COUNT=2\nBACKUP_S3_NAME=Primary\nBACKUP_S3_BUCKET=first-bucket\n'
        'BACKUP_S3_ACCESS_KEY=first-id\nBACKUP_S3_SECRET_KEY=first-secret\n'
        'BACKUP_S3_PREFIX=/nightly/bot/\nBACKUP_S3_REGION=eu-west-1\nBACKUP_S3_ENDPOINT=\n'
        f'{name_line}'
        'BACKUP_S3_2_BUCKET=second-bucket\nBACKUP_S3_2_PREFIX=\nBACKUP_S3_2_LIMIT_GB=\n'
        'BACKUP_S3_2_ACCESS_KEY=second-id\nBACKUP_S3_2_SECRET_KEY=second-secret\n'
        'BACKUP_S3_2_RETAIN_UNIT=count\nBACKUP_S3_2_RETAIN_DAYS=0\n'
        'BACKUP_S3_2_ENDPOINT=http://127.0.0.1:9000\nREGION=unrelated\n',
        encoding='utf-8',
    )
    monkeypatch.setenv('BACKUP_S3_BUCKET', 'environment-bucket')
    monkeypatch.setenv('BACKUP_S3_LIMIT_GB', '12')
    targets, errors = load_s3_targets()
    assert not errors
    first, second = targets
    assert (first.name, first.bucket, first.prefix) == ('Primary', 'environment-bucket', 'nightly/bot')
    assert (first.region, first.limit_gb, first.endpoint) == ('eu-west-1', 12, None)
    assert (second.name, second.bucket, second.prefix) == (expected_name, 'second-bucket', '')
    assert (second.region, second.limit_gb, second.endpoint) == ('us-east-1', 0, 'http://127.0.0.1:9000')
    assert (second.retain_unit, second.retain_days) == ('count', 0)
    assert second.secret_key.get_secret_value() == 'second-secret'


@pytest.mark.parametrize('count', ['0', '6', 'fixture-secret-1'])
def test_bad_count_returns_one_safe_error(monkeypatch, count):
    configure(monkeypatch)
    monkeypatch.setenv('BACKUP_S3_COUNT', count)
    targets, errors = load_s3_targets()
    assert not targets
    assert errors == [DeliveryResult('S3', False, 'BACKUP_S3_COUNT должен быть от 1 до 5')]


def test_five_slots_do_not_share_credentials(monkeypatch):
    monkeypatch.setenv('BACKUP_S3_COUNT', '5')
    for number in range(1, 6):
        configure(monkeypatch, number)
    monkeypatch.delenv('BACKUP_S3_2_SECRET_KEY')
    targets, errors = load_s3_targets()
    assert [target.name for target in targets] == ['S3 #1', 'S3 #3', 'S3 #4', 'S3 #5']
    for target, number in zip(targets, (1, 3, 4, 5), strict=True):
        assert target.access_key.get_secret_value() == f'fixture-access-{number}'
        assert target.secret_key.get_secret_value() == f'fixture-secret-{number}'
    assert errors == [DeliveryResult('S3 #2', False, 'Проверьте настройки хранилища')]


@pytest.mark.parametrize(
    ('field', 'value'),
    [
        ('REGION', ' '),
        ('BUCKET', ' '),
        ('ACCESS_KEY', ''),
        ('SECRET_KEY', '  '),
        ('RETAIN_UNIT', 'weeks'),
        ('RETAIN_DAYS', '-1'),
        ('LIMIT_GB', '-1'),
        ('ENDPOINT', 'https://user:fixture-secret-1@example.org'),
        ('ENDPOINT', 'https://storage.example.org?token=fixture-secret-1'),
        ('ENDPOINT', 'ftp://storage.example.org'),
        ('ENDPOINT', 'https://storage.example.org#fixture-secret-1'),
        ('ENDPOINT', 'http://storage.example.org'),
        ('ENDPOINT', 'http://localhost\\@storage.example.org'),
    ],
)
def test_invalid_first_target_does_not_block_second(monkeypatch, field, value):
    configure(monkeypatch)
    configure(monkeypatch, 2)
    monkeypatch.setenv('BACKUP_S3_COUNT', '2')
    monkeypatch.setenv('BACKUP_S3_' + field, value)
    monkeypatch.setenv('BACKUP_S3_2_ENDPOINT', 'https://storage.example.org')
    targets, errors = load_s3_targets()
    assert [target.name for target in targets] == ['S3 #2']
    assert errors == [DeliveryResult('S3 #1', False, 'Проверьте настройки хранилища')]
    assert 'fixture-secret-1' not in repr(errors)


def test_unreadable_dotenv_has_safe_error(tmp_path):
    (tmp_path / '.env').write_bytes(b'BACKUP_S3_ACCESS_KEY=fixture-access-1\xff')
    assert load_s3_targets() == ([], [DeliveryResult('S3', False, 'Не удалось прочитать настройки S3')])


def test_empty_environment_values_override_dotenv(monkeypatch, tmp_path):
    configure(monkeypatch)
    (tmp_path / '.env').write_text(
        'BACKUP_S3_PREFIX=nightly\nBACKUP_S3_LIMIT_GB=2\nBACKUP_S3_ENDPOINT=https://storage.example.org\n',
        encoding='utf-8',
    )
    for field in ('PREFIX', 'LIMIT_GB', 'ENDPOINT'):
        monkeypatch.setenv('BACKUP_S3_' + field, '')
    (target,), errors = load_s3_targets()
    assert not errors
    assert (target.prefix, target.limit_gb, target.endpoint) == ('', 0, None)


@pytest.mark.parametrize(
    'endpoint', ['http://localhost:9000/', 'http://[::1]:9000/', 'https://storage.example.org/s3/']
)
def test_endpoints_strip_trailing_slashes(monkeypatch, endpoint):
    configure(monkeypatch)
    monkeypatch.setenv('BACKUP_S3_ENDPOINT', endpoint)
    (target,), errors = load_s3_targets()
    assert not errors
    assert target.endpoint == endpoint.rstrip('/')


def test_startup_error_does_not_expose_dotenv_credentials(tmp_path):
    from unittest.mock import patch

    from pydantic import ValidationError

    (tmp_path / '.env').write_text('BACKUP_S3_ACCESS_KEY=fixture-id\nBACKUP_S3_SECRET_KEY=fixture-secret\n')
    with patch.dict(os.environ, {}, clear=True), pytest.raises(ValidationError) as failure:
        Settings()
    diagnostic = str(failure.value)
    assert 'BOT_TOKEN' in diagnostic
    assert 'fixture-secret' not in diagnostic
    assert 'fixture-id' not in diagnostic
