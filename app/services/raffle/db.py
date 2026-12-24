"""Мелкие помощники SQL, общие для PostgreSQL (прод) и SQLite (тесты)."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from sqlalchemy import Table
from sqlalchemy.ext.asyncio import AsyncSession


def dialect_insert(db: AsyncSession):
    """``insert`` диалекта сессии (PostgreSQL или SQLite) с ``on_conflict_*``."""
    if db.bind.dialect.name == 'postgresql':
        from sqlalchemy.dialects.postgresql import insert
    else:
        from sqlalchemy.dialects.sqlite import insert
    return insert


async def insert_ignore(
    db: AsyncSession,
    table: Table,
    values: dict[str, Any],
    *,
    conflict_columns: Sequence[str],
    returning: str | None = 'id',
) -> Any | None:
    """``INSERT … ON CONFLICT (cols) DO NOTHING [RETURNING col]``.

    Возвращает значение ``returning`` вставленной строки или ``None``, если
    строка уже была. С ``returning=None`` — ``True``/``None``.
    """
    insert = dialect_insert(db)
    statement = insert(table).values(**values).on_conflict_do_nothing(index_elements=list(conflict_columns))
    if returning is not None:
        statement = statement.returning(table.c[returning])
        result = await db.execute(statement)
        return result.scalar_one_or_none()
    result = await db.execute(statement)
    return True if (result.rowcount or 0) > 0 else None
