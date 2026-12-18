"""Every handler registered from app/handlers/admin is admin-gated by itself.

An FSM state alone is not a gate: a demoted admin keeps the stored state, and
any future path that sets an Admin* state for a regular user would otherwise
open pricing, promo groups or offers to them (BOT-13). Handlers shared with
support moderators carry an inline ``is_admin or is_moderator`` check instead
and are listed explicitly below.
"""

from __future__ import annotations

import ast
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
ADMIN_HANDLERS = ROOT / 'app' / 'handlers' / 'admin'

OBSERVERS = {
    'message',
    'edited_message',
    'callback_query',
    'inline_query',
    'chosen_inline_result',
    'pre_checkout_query',
    'chat_member',
    'my_chat_member',
    'poll_answer',
}
GATE_DECORATORS = {'admin_required'}

# Ticket/support handlers are open to support moderators, so they check
# ``settings.is_admin(...) or SupportSettingsService.is_moderator(...)`` inline.
MODERATOR_GATED = {
    ('support_settings.py', 'delete_sent_message'),
    ('tickets.py', 'show_admin_tickets'),
    ('tickets.py', 'close_all_open_admin_tickets'),
    ('tickets.py', 'view_admin_ticket'),
    ('tickets.py', 'reply_to_admin_ticket'),
    ('tickets.py', 'handle_admin_ticket_reply'),
    ('tickets.py', 'handle_admin_block_duration_input'),
    ('tickets.py', 'close_admin_ticket'),
    ('tickets.py', 'block_user_in_ticket'),
    ('tickets.py', 'unblock_user_in_ticket'),
    ('tickets.py', 'block_user_permanently'),
    ('tickets.py', 'cancel_admin_ticket_reply'),
    ('tickets.py', 'send_admin_ticket_attachments'),
    ('tickets.py', 'admin_delete_message'),
}


def _name(node: ast.AST) -> str:
    target = node.func if isinstance(node, ast.Call) else node
    if isinstance(target, ast.Attribute):
        return target.attr
    if isinstance(target, ast.Name):
        return target.id
    return ast.unparse(target)


def _registrations(tree: ast.AST) -> list[tuple[str, ast.AST, int]]:
    """(handler expression, line) for ``<x>.<observer>.register(fn, ...)`` and ``@<x>.<observer>(...)``."""
    found: list[tuple[str, ast.AST, int]] = []
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == 'register'
            and isinstance(node.func.value, ast.Attribute)
            and node.func.value.attr in OBSERVERS
            and node.args
        ):
            found.append(('register', node.args[0], node.lineno))
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for decorator in node.decorator_list:
                if (
                    isinstance(decorator, ast.Call)
                    and isinstance(decorator.func, ast.Attribute)
                    and decorator.func.attr in OBSERVERS
                ):
                    found.append(('decorator', ast.Name(id=node.name), decorator.lineno))
    return found


def _calls(fn: ast.AST) -> set[str]:
    return {_name(node) for node in ast.walk(fn) if isinstance(node, ast.Call)}


def _violations() -> list[str]:
    problems: list[str] = []
    total = 0
    for path in sorted(ADMIN_HANDLERS.rglob('*.py')):
        rel = path.relative_to(ADMIN_HANDLERS).as_posix()
        tree = ast.parse(path.read_text(encoding='utf-8'))
        functions: dict[str, list[ast.AST]] = {}
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                functions.setdefault(node.name, []).append(node)

        for _kind, expr, line in _registrations(tree):
            total += 1
            # register(admin_required(fn), ...) gates at registration time.
            if isinstance(expr, ast.Call) and _name(expr) in GATE_DECORATORS and expr.args:
                continue
            name = _name(expr)
            candidates = functions.get(name)
            if not candidates:
                problems.append(f'{rel}:{line} handler {name!r} could not be resolved to a function in the module')
                continue
            for fn in candidates:
                decorators = {_name(d) for d in fn.decorator_list}
                if decorators & GATE_DECORATORS:
                    continue
                if (rel, name) in MODERATOR_GATED:
                    calls = _calls(fn)
                    if {'is_admin', 'is_moderator'} <= calls:
                        continue
                    problems.append(f'{rel}:{fn.lineno} {name} is listed as moderator-gated but has no inline check')
                    continue
                problems.append(f'{rel}:{fn.lineno} {name} has no @admin_required')
    assert total > 100, f'registration scan found only {total} admin handlers; the scanner is broken'
    return problems


def test_every_admin_handler_is_gated() -> None:
    problems = _violations()
    assert not problems, 'Admin handlers without an admin gate:\n' + '\n'.join(problems)


def test_moderator_allowlist_has_no_stale_entries() -> None:
    present = set()
    for path in ADMIN_HANDLERS.rglob('*.py'):
        rel = path.relative_to(ADMIN_HANDLERS).as_posix()
        tree = ast.parse(path.read_text(encoding='utf-8'))
        present |= {
            (rel, node.name) for node in ast.walk(tree) if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        }
    assert not (MODERATOR_GATED - present)
