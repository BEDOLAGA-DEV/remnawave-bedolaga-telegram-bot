"""Явный период автоплатежа пишет только выбор пользователя или админа.

``Subscription.autopay_period_days`` хранит выбор из пикера автоплатежа
(``update_subscription_autopay``). Покупки и продления записывают оплаченный
срок в ``last_purchased_period_days``: иначе разовая покупка на год молча
переключила бы следующее автосписание на годовую цену и отключила
``DEFAULT_AUTOPAY_PERIOD_DAYS``.
"""

from __future__ import annotations

import ast
from pathlib import Path


APP = Path(__file__).resolve().parents[2] / 'app'
FIELD = 'autopay_period_days'
ALLOWED_FUNCTIONS = {('database/crud/subscription.py', 'update_subscription_autopay')}


def _writes(tree: ast.AST):
    stack: list[str] = []

    def visit(node: ast.AST):
        is_function = isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
        if is_function:
            stack.append(node.name)
        targets: list[ast.AST] = []
        if isinstance(node, ast.Assign):
            targets = list(node.targets)
        elif isinstance(node, ast.AugAssign | ast.AnnAssign):
            targets = [node.target]
        for target in targets:
            if isinstance(target, ast.Attribute) and target.attr == FIELD:
                yield node.lineno, stack[-1] if stack else '<module>'
        if isinstance(node, ast.Call):
            for keyword in node.keywords:
                if keyword.arg == FIELD:
                    yield node.lineno, stack[-1] if stack else '<module>'
            if (
                isinstance(node.func, ast.Name)
                and node.func.id == 'setattr'
                and len(node.args) >= 2
                and isinstance(node.args[1], ast.Constant)
                and node.args[1].value == FIELD
            ):
                yield node.lineno, stack[-1] if stack else '<module>'
        for child in ast.iter_child_nodes(node):
            yield from visit(child)
        if is_function:
            stack.pop()

    yield from visit(tree)


def test_purchase_paths_do_not_overwrite_explicit_autopay_period() -> None:
    offenders = []
    for path in sorted(APP.rglob('*.py')):
        relative = path.relative_to(APP).as_posix()
        for line, function in _writes(ast.parse(path.read_text(encoding='utf-8'))):
            if relative == 'database/models.py' or (relative, function) in ALLOWED_FUNCTIONS:
                continue
            offenders.append(f'{relative}:{line} ({function})')

    assert not offenders, 'autopay_period_days пишется вне выбора периода: ' + ', '.join(offenders)
