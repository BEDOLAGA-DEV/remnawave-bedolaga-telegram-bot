"""Проверки архива бекапа перед восстановлением.

Восстановление исполняет содержимое архива, поэтому архиву нельзя доверять больше,
чем самому файлу: его мог собрать кто угодно, у кого есть доступ к загрузке.

* ``metadata.json`` указывает путь к дампу. Абсолютный путь или ``..`` уводили
  чтение за пределы распакованного архива — например, SQLite-«дампом» становился
  любой файл контейнера.
* SQL-дамп выполняется через ``psql``, а ``psql`` понимает мета-команды: ``\\!``
  запускает shell, ``\\o |cmd`` и ``\\copy ... program`` — тоже. Дамп от
  ``pg_dump --format=plain`` их не содержит, кроме ``\\restrict``/``\\unrestrict``
  (pg_dump 17.6+) и данных внутри ``COPY ... FROM stdin``, поэтому всё остальное
  с обратной косой чертой отвергается.

Проверка повторяет лексику ``psql`` ровно настолько, чтобы не принять за данные
``COPY`` то, что ``psql`` выполнит как команду: строки и комментарии, внутри
которых стоит текст ``COPY``, начала блока данных не открывают. Вне блока данных
обратная косая черта запрещена целиком, поэтому её роль в экранировании строк
учитывать не нужно. Последнюю линию защиты держит ``-v ON_ERROR_STOP=1``: если
сервер отверг ``COPY``, ``psql`` останавливается, а не читает данные как команды.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from pathlib import Path


class UnsafeBackupError(ValueError):
    """Архив бекапа не прошёл проверку и восстанавливаться не будет."""


# pg_dump 17.6+ обрамляет дамп этими командами (защита от CVE-2025-8714).
_PG_DUMP_META_RE = re.compile(r'\\(?:restrict|unrestrict) [A-Za-z0-9]+\s*')
_COPY_FROM_STDIN_RE = re.compile(r'\s*COPY\s.+\sFROM\s+stdin\s*', re.IGNORECASE | re.DOTALL)
_DOLLAR_QUOTE_RE = re.compile(r'\$(?:[A-Za-z_\x80-\U0010ffff][A-Za-z0-9_\x80-\U0010ffff]*)?\$')
_IDENT_CHAR_RE = re.compile(r'[A-Za-z0-9_$\x80-\U0010ffff]')


def resolve_archive_member(base: Path, relative: str) -> Path:
    """Путь внутри распакованного архива; всё, что уводит наружу, — ошибка."""
    if not isinstance(relative, str) or not relative:
        raise UnsafeBackupError('Путь к дампу в метаданных бекапа пуст или не строка')
    candidate = Path(relative)
    if candidate.is_absolute():
        raise UnsafeBackupError(f'Абсолютный путь к дампу в метаданных бекапа: {relative}')
    base_resolved = base.resolve()
    resolved = (base_resolved / candidate).resolve()
    if resolved == base_resolved or not resolved.is_relative_to(base_resolved):
        raise UnsafeBackupError(f'Путь к дампу выходит за пределы архива: {relative}')
    return resolved


def validate_psql_script_lines(lines: Iterable[str]) -> None:
    """Отвергает SQL-дамп, в котором ``psql`` выполнил бы мета-команду."""
    quote: str | None = None  # "'", '"' или тег долларовой строки
    comment_depth = 0
    statement: list[str] = []
    in_copy_data = False

    for line_number, raw_line in enumerate(lines, start=1):
        line = raw_line.rstrip('\r\n')

        if in_copy_data:
            # Данные COPY psql передаёт серверу как есть, до строки «\.».
            if line == '\\.':
                in_copy_data = False
            continue

        at_statement_start = quote is None and comment_depth == 0 and not ''.join(statement).strip()
        if at_statement_start and _PG_DUMP_META_RE.fullmatch(line):
            continue

        if '\\' in line:
            raise UnsafeBackupError(f'Мета-команда psql или обратная косая черта в дампе, строка {line_number}')

        index = 0
        length = len(line)
        while index < length:
            char = line[index]

            if comment_depth:
                if line.startswith('*/', index):
                    comment_depth -= 1
                    index += 2
                elif line.startswith('/*', index):
                    comment_depth += 1
                    index += 2
                else:
                    index += 1
                continue

            if quote is not None:
                if quote in ("'", '"'):
                    if char == quote:
                        quote = None
                    statement.append(char)
                    index += 1
                elif line.startswith(quote, index):
                    statement.append(quote)
                    index += len(quote)
                    quote = None
                else:
                    statement.append(char)
                    index += 1
                continue

            if line.startswith('--', index):
                break
            if line.startswith('/*', index):
                comment_depth = 1
                index += 2
                continue
            if char in ("'", '"'):
                quote = char
                statement.append(char)
                index += 1
                continue
            if char == '$':
                previous = line[index - 1] if index else ''
                match = _DOLLAR_QUOTE_RE.match(line, index)
                if match and not (previous and _IDENT_CHAR_RE.fullmatch(previous)):
                    quote = match.group(0)
                    statement.append(quote)
                    index = match.end()
                    continue
            if char == ';':
                if _COPY_FROM_STDIN_RE.fullmatch(''.join(statement)):
                    in_copy_data = True
                statement = []
                index += 1
                continue

            statement.append(char)
            index += 1

        statement.append('\n')


def validate_psql_script(path: Path) -> None:
    """Проверяет файл дампа построчно, не читая его в память целиком."""
    with path.open(encoding='utf-8', errors='strict') as dump:
        validate_psql_script_lines(dump)
