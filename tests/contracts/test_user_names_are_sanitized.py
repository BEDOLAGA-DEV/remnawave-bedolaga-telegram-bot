"""Telegram names reach the users table only through sanitize_telegram_name (INJ-7).

AuthMiddleware and the user CRUD sanitize names, but /start, the cabinet
Telegram logins and account linking assigned the raw value right after, so
users.first_name could hold live ``<a href=...>`` markup. Every sink escapes
today; this keeps the stored value safe for the next one that does not.

Rule for handlers, cabinet routes and middlewares: an assignment to
``<obj>.first_name`` / ``<obj>.last_name`` takes ``sanitize_telegram_name(...)``,
a constant, or a local variable assigned from ``sanitize_telegram_name(...)``
in the same function.
"""

from __future__ import annotations

import ast
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
SCANNED = ('app/handlers', 'app/cabinet/routes', 'app/middlewares')
NAME_FIELDS = {'first_name', 'last_name'}


def _is_sanitize_call(node: ast.AST) -> bool:
    if not isinstance(node, ast.Call):
        return False
    func = node.func
    name = func.attr if isinstance(func, ast.Attribute) else getattr(func, 'id', None)
    return name == 'sanitize_telegram_name'


def _sanitized_locals(function: ast.AST) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(function):
        if isinstance(node, ast.Assign) and _is_sanitize_call(node.value):
            names |= {target.id for target in node.targets if isinstance(target, ast.Name)}
    return names


def _violations() -> list[str]:
    problems: list[str] = []
    for directory in SCANNED:
        for path in sorted((ROOT / directory).rglob('*.py')):
            tree = ast.parse(path.read_text(encoding='utf-8'))
            for function in ast.walk(tree):
                if not isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    continue
                safe_locals = _sanitized_locals(function)
                for node in ast.walk(function):
                    if not isinstance(node, ast.Assign):
                        continue
                    if not any(isinstance(t, ast.Attribute) and t.attr in NAME_FIELDS for t in node.targets):
                        continue
                    value = node.value
                    if _is_sanitize_call(value) or isinstance(value, ast.Constant):
                        continue
                    if isinstance(value, ast.Name) and value.id in safe_locals:
                        continue
                    rel = path.relative_to(ROOT).as_posix()
                    problems.append(f'{rel}:{node.lineno} {ast.unparse(node)}')
    return sorted(set(problems))


def test_names_are_sanitized_before_storage() -> None:
    problems = _violations()
    assert not problems, 'Raw Telegram/user names assigned without sanitize_telegram_name:\n' + '\n'.join(problems)
