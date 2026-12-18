"""Контекст сборки не уносит в образ данные и секреты с хоста.

``make up`` собирает образ прямо в рабочем каталоге установки, а ``COPY . .``
кладёт в слой всё, что не исключено. Тома скрывают эти файлы во время работы,
но слои образа хранят их: полные дампы базы из ./data/backups, загрузки
пользователей и копии .env уезжали бы вместе с образом при push или save.
"""

from __future__ import annotations

from pathlib import Path

import pytest


DOCKERIGNORE = Path(__file__).resolve().parent.parent / '.dockerignore'


def _patterns() -> list[str]:
    lines = DOCKERIGNORE.read_text(encoding='utf-8').splitlines()
    return [line.strip() for line in lines if line.strip() and not line.lstrip().startswith('#')]


@pytest.mark.parametrize('pattern', ['data/', 'uploads/', '**/backups/', '.env*', '.codex/'])
def test_host_data_and_secrets_are_excluded(pattern: str) -> None:
    assert pattern in _patterns()


def test_env_example_is_the_only_env_file_kept() -> None:
    patterns = _patterns()
    env_exceptions = [p for p in patterns if p.startswith('!.env')]

    assert env_exceptions == ['!.env.example']
    # Исключение работает, только если стоит после общего правила.
    assert patterns.index('!.env.example') > patterns.index('.env*')
