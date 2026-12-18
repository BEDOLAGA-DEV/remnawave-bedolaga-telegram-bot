"""Восстановление не доверяет архиву бекапа больше, чем самому файлу.

* путь к дампу из ``metadata.json`` не выходит за пределы распакованного архива;
* SQL-дамп с мета-командами ``psql`` (``\\!`` — это shell) не исполняется;
* ``psql`` запускается без ``~/.psqlrc`` и останавливается на первой ошибке.
"""

from __future__ import annotations

import io
import json
import tarfile
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.services import backup_service as backup_module
from app.services.backup_restore_safety import (
    UnsafeBackupError,
    resolve_archive_member,
    validate_psql_script_lines,
)
from app.services.backup_service import BackupService


PG_DUMP_SAMPLE = """--
-- PostgreSQL database dump
--

\\restrict Zb3k9QxT1

SET statement_timeout = 0;
SET standard_conforming_strings = on;
SELECT pg_catalog.set_config('search_path', '', false);

CREATE FUNCTION public.touch() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
  NEW.updated_at := now(); -- COPY x FROM stdin;
  RETURN NEW;
END;
$$;

CREATE TABLE public.users (
    id integer NOT NULL,
    note text DEFAULT 'it''s; fine'::text
);

--
-- Data for Name: users; Type: TABLE DATA; Schema: public; Owner: -
--

COPY public.users (id, note) FROM stdin;
1\t\\N
\\N\tstarts with a null
2\tback\\\\slash \\! not a command here
\\.


SELECT pg_catalog.setval('public.users_id_seq', 2, true);

\\unrestrict Zb3k9QxT1
"""


def _lines(text: str) -> list[str]:
    return text.splitlines(keepends=True)


def test_plain_pg_dump_is_accepted() -> None:
    validate_psql_script_lines(_lines(PG_DUMP_SAMPLE))


@pytest.mark.parametrize(
    'script',
    [
        '\\! id\n',
        'SELECT 1;\n\\! id\n',
        'SELECT 1; \\! id\n',
        'SELECT 1 \\g |id\n',
        "\\copy users FROM PROGRAM 'id'\n",
        '\\o |sh\nSELECT 1;\n',
        '\\i /etc/passwd\n',
        # Блок данных COPY закрыт — дальше снова команды.
        'COPY t (a) FROM stdin;\n1\n\\.\n\\! id\n',
    ],
)
def test_meta_commands_are_rejected(script: str) -> None:
    with pytest.raises(UnsafeBackupError):
        validate_psql_script_lines(_lines(script))


@pytest.mark.parametrize(
    'script',
    [
        # COPY внутри долларовой строки — для psql это текст, а не начало данных.
        'SELECT $$\nCOPY t FROM stdin;\n$$;\n\\! id\n\\.\n',
        # То же внутри обычной строки и блочного комментария.
        "SELECT '\nCOPY t FROM stdin;\n';\n\\! id\n\\.\n",
        '/*\nCOPY t FROM stdin;\n*/\n\\! id\n\\.\n',
        # Строчный комментарий не завершает оператор.
        '-- COPY t FROM stdin;\n\\! id\n\\.\n',
        # COPY без завершающей точки с запятой ещё не начал приём данных.
        'COPY t FROM stdin\n\\! id\n\\.\n',
        # COPY TO не принимает данные.
        'COPY t TO stdout;\n\\! id\n',
    ],
)
def test_copy_lookalikes_do_not_open_a_data_block(script: str) -> None:
    with pytest.raises(UnsafeBackupError):
        validate_psql_script_lines(_lines(script))


def test_restrict_must_stand_alone() -> None:
    with pytest.raises(UnsafeBackupError):
        validate_psql_script_lines(_lines('\\restrict abc \\! id\n'))


@pytest.mark.parametrize('relative', ['/etc/passwd', '../outside.sql', 'sub/../../outside.sql', '.', ''])
def test_archive_member_outside_is_rejected(tmp_path: Path, relative: str) -> None:
    with pytest.raises(UnsafeBackupError):
        resolve_archive_member(tmp_path, relative)


def test_archive_member_inside_is_resolved(tmp_path: Path) -> None:
    assert resolve_archive_member(tmp_path, 'database.sql') == (tmp_path / 'database.sql').resolve()


def _service(tmp_path: Path) -> BackupService:
    svc = BackupService.__new__(BackupService)
    svc.backup_dir = tmp_path / 'backups'
    svc.backup_dir.mkdir()
    svc.data_dir = tmp_path / 'data'
    svc.bot = None
    svc._invalidate_restored_caches = MagicMock()
    return svc


def _archive(path: Path, metadata: dict, members: dict[str, bytes] | None = None) -> Path:
    with tarfile.open(path, 'w:gz') as tar:
        for name, payload in {'metadata.json': json.dumps(metadata).encode(), **(members or {})}.items():
            info = tarfile.TarInfo(name=name)
            info.size = len(payload)
            tar.addfile(info, io.BytesIO(payload))
    return path


async def test_absolute_database_path_is_not_restored(tmp_path: Path) -> None:
    svc = _service(tmp_path)
    outside = tmp_path / 'outside.sqlite'
    outside.write_bytes(b'not yours')
    svc._restore_sqlite = AsyncMock()
    archive = _archive(
        svc.backup_dir / 'evil.tar.gz',
        {'database': {'type': 'sqlite', 'path': str(outside)}},
    )

    success, _message = await svc.restore_backup(str(archive))

    assert success is False
    svc._restore_sqlite.assert_not_awaited()


async def test_parent_database_path_is_not_restored(tmp_path: Path) -> None:
    svc = _service(tmp_path)
    svc._restore_postgres_json = AsyncMock()
    archive = _archive(
        svc.backup_dir / 'evil.tar.gz',
        {'database': {'type': 'postgresql', 'format': 'json', 'path': '../../outside.json'}},
    )

    success, _message = await svc.restore_backup(str(archive))

    assert success is False
    svc._restore_postgres_json.assert_not_awaited()


class _Proc:
    returncode = 0

    async def communicate(self):
        return b'', b''


async def test_psql_runs_without_psqlrc_and_stops_on_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    svc = _service(tmp_path)
    dump = tmp_path / 'database.sql'
    dump.write_text(PG_DUMP_SAMPLE, encoding='utf-8')
    monkeypatch.setattr(svc, '_resolve_command_path', lambda *_: '/usr/bin/psql')
    spawn = AsyncMock(return_value=_Proc())
    monkeypatch.setattr(backup_module.asyncio, 'create_subprocess_exec', spawn)

    await svc._restore_postgres(dump, clear_existing=True)

    assert spawn.await_count == 2
    for call in spawn.await_args_list:
        argv = call.args
        assert argv[:4] == ('/usr/bin/psql', '-X', '-v', 'ON_ERROR_STOP=1')


async def test_unsafe_dump_is_rejected_before_schema_is_dropped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    svc = _service(tmp_path)
    dump = tmp_path / 'database.sql'
    dump.write_text('SELECT 1;\n\\! touch /tmp/pwned\n', encoding='utf-8')
    monkeypatch.setattr(svc, '_resolve_command_path', lambda *_: '/usr/bin/psql')
    spawn = AsyncMock(return_value=_Proc())
    monkeypatch.setattr(backup_module.asyncio, 'create_subprocess_exec', spawn)

    with pytest.raises(UnsafeBackupError):
        await svc._restore_postgres(dump, clear_existing=True)

    spawn.assert_not_awaited()
