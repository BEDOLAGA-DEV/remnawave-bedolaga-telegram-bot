"""Redis и база в compose-файлах: пароль по желанию, вытеснение и сети.

* Пароль Redis включается переменной REDIS_PASSWORD из .env; без неё Redis
  стартует как раньше — обновление не ломает установки, где пароля нет.
* ``volatile-lru``: под нехваткой памяти вытесняется кэш с TTL, а не состояния
  FSM и прочие ключи без срока жизни.
* База и Redis не висят в сети панели: любой контейнер панели иначе ходил бы к
  ним напрямую. Сам бот в сети панели остаётся — через неё он ходит в API.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest
import yaml


REPO_ROOT = Path(__file__).resolve().parent.parent
COMPOSE_FILES = ('docker-compose.yml', 'docker-compose.local.yml')
SH = shutil.which('sh') or '/bin/sh'


def _compose(name: str) -> dict:
    return yaml.safe_load((REPO_ROOT / name).read_text(encoding='utf-8'))


def _unescape(value: str) -> str:
    """Compose превращает ``$$`` в ``$`` перед запуском контейнера."""
    return value.replace('$$', '$')


def _redis_argv(name: str, password: str) -> list[str]:
    """Аргументы redis-server после раскрытия командной строки сервиса в sh."""
    command = _compose(name)['services']['redis']['command']
    assert command[:2] == ['sh', '-c']
    script = _unescape(command[2])
    assert script.startswith('exec redis-server ')
    script = script.replace('exec redis-server', "printf '%s\\n' redis-server", 1)
    result = subprocess.run(  # noqa: S603 - команда из compose-файла репозитория
        [SH, '-c', script],
        env={'PATH': '/usr/bin:/bin', 'REDIS_PASSWORD': password},
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout.splitlines()


@pytest.mark.parametrize('name', COMPOSE_FILES)
def test_redis_without_password_starts_as_before(name: str) -> None:
    argv = _redis_argv(name, '')

    assert '--requirepass' not in argv
    assert argv[argv.index('--maxmemory-policy') + 1] == 'volatile-lru'


@pytest.mark.parametrize('name', COMPOSE_FILES)
def test_redis_password_is_enabled_from_env(name: str) -> None:
    argv = _redis_argv(name, 'p@ss w0rd')

    assert argv[argv.index('--requirepass') + 1] == 'p@ss w0rd'


@pytest.mark.parametrize('name', COMPOSE_FILES)
def test_redis_gets_password_from_dotenv_and_healthcheck_authenticates(name: str) -> None:
    service = _compose(name)['services']['redis']

    assert service['environment']['REDIS_PASSWORD'] == '${REDIS_PASSWORD:-}'
    healthcheck = _unescape(service['healthcheck']['test'][1])
    assert 'REDISCLI_AUTH="$REDIS_PASSWORD"' in healthcheck
    assert 'PONG' in healthcheck


@pytest.mark.parametrize('name', COMPOSE_FILES)
def test_data_stores_stay_off_the_panel_network(name: str) -> None:
    services = _compose(name)['services']

    for store in ('postgres', 'redis'):
        assert services[store]['networks'] == ['bot_network'], f'{store} в {name}'


def test_bot_keeps_panel_network_in_local_compose() -> None:
    bot = _compose('docker-compose.local.yml')['services']['bot']

    assert 'remnawave-network' in bot['networks']
