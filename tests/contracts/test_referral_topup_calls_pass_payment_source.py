"""Сторож: каждый вызов process_referral_topup передаёт платёж-источник.

Комиссия пригласившего ссылается на платёж приглашённого
(``referral_earnings.source_transaction_id``): по этой ссылке комиссия
сторнируется при возврате или оспаривании платежа и исключается из суммы к
выводу. Новый платёжный путь без ``source_transaction_id=`` дал бы начисления,
которые нельзя адресно откатить. Сторож разбирает код и проверяет себя на
синтетическом примере, чтобы не ослепнуть от переименования.
"""

from __future__ import annotations

import ast
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
APP = ROOT / 'app'
FUNCTION = 'process_referral_topup'
REQUIRED_KEYWORD = 'source_transaction_id'


def _called_name(node: ast.Call) -> str | None:
    if isinstance(node.func, ast.Name):
        return node.func.id
    if isinstance(node.func, ast.Attribute):
        return node.func.attr
    return None


def _violations(source: str, filename: str) -> list[str]:
    found = []
    for node in ast.walk(ast.parse(source, filename=filename)):
        if not isinstance(node, ast.Call) or _called_name(node) != FUNCTION:
            continue
        keywords = {kw.arg for kw in node.keywords}
        if REQUIRED_KEYWORD not in keywords and None not in keywords:  # None — распаковка **kwargs
            found.append(f'{filename}:{node.lineno}')
    return found


def _app_calls() -> tuple[int, list[str]]:
    calls, violations = 0, []
    for path in sorted(APP.rglob('*.py')):
        source = path.read_text(encoding='utf-8')
        if FUNCTION not in source:
            continue
        relative = path.relative_to(ROOT).as_posix()
        tree = ast.parse(source, filename=relative)
        calls += sum(1 for n in ast.walk(tree) if isinstance(n, ast.Call) and _called_name(n) == FUNCTION)
        violations += _violations(source, relative)
    return calls, violations


def test_guard_detects_a_call_without_payment_source() -> None:
    bad = 'async def f(db):\n    await process_referral_topup(db, 1, 100, bot)\n'
    good = 'async def f(db, tx):\n    await svc.process_referral_topup(db, 1, 100, source_transaction_id=tx.id)\n'
    assert _violations(bad, 'bad.py') == ['bad.py:2']
    assert _violations(good, 'good.py') == []


def test_every_referral_topup_call_passes_payment_source() -> None:
    calls, violations = _app_calls()
    assert calls >= 30, f'сторож нашёл подозрительно мало вызовов ({calls}) — проверь поиск'
    assert violations == [], f'process_referral_topup без source_transaction_id=: {violations}'
