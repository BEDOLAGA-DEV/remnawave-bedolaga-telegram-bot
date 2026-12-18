"""Защита CSV-выгрузок от формул в ячейках.

Excel и LibreOffice исполняют ячейку как формулу, если она начинается с ``=``,
``+``, ``-``, ``@``, табуляции или перевода строки. В выгрузках есть значения,
которые задаёт пользователь (имя, ник, почта), поэтому каждую строковую ячейку
пропускаем через ``sanitize_csv_cell``.
"""

from __future__ import annotations

from typing import Any


_FORMULA_PREFIXES: tuple[str, ...] = ('=', '+', '-', '@', '\t', '\r')


def sanitize_csv_cell(value: str) -> str:
    """Prefix a cell that a spreadsheet would treat as a formula with a single quote."""
    if value and value.startswith(_FORMULA_PREFIXES):
        return f"'{value}"
    return value


def sanitize_csv_row(row: dict[str, Any]) -> dict[str, Any]:
    """Same row with every string value sanitized; numbers stay numbers."""
    return {key: sanitize_csv_cell(value) if isinstance(value, str) else value for key, value in row.items()}
