"""Сторож: оплаченный срок двигает якоря цикла MONTH_PAID_PERIOD.

Месячная база в режиме MONTH_PAID_PERIOD обновляется от начала оплаченного
периода (``traffic_cycle_anchor_at``) и от начала уже оплаченного следующего
(``traffic_cycle_next_anchor_at``). Ревью 2026-12-24 нашло пути, которые ставят
``start_date``/двигают ``end_date`` мимо CRUD ``extend_subscription``: классическая
покупка в боте и Mini App, покупка админом за баланс, замена, оживление,
активация pending, переключение тарифа, метод модели у рекуррентных шлюзов.
Якорь там не двигался, и цикл расходился с оплаченным периодом.

Сторож не список: по AST всего ``app/`` находит функции, которые присваивают
``start_date`` или двигают ``end_date`` вперёд, и требует в той же функции одно из:

* ``advance_paid_period(...)`` / ``restart_paid_period(...)`` — общий помощник;
* вызов CRUD ``extend_subscription(db, ...)`` — он ведёт якоря сам (флаг
  ``paid_period``); оставшиеся присваивания в таких функциях — бонусные секунды
  триала или суточная ветка.

Остальные места перечислены в ``KNOWN_NOT_PAID_TERM`` с причиной.
"""

from __future__ import annotations

import ast
import pathlib


APP = pathlib.Path(__file__).resolve().parents[2] / 'app'
HELPERS = {'advance_paid_period', 'restart_paid_period'}

#: Функции, которые ставят даты, но оплаченный срок не начинают и не продлевают.
KNOWN_NOT_PAID_TERM: dict[str, str] = {
    'app/cabinet/routes/admin_bulk_actions.py::_do_activate_subscription': 'массовая активация админом: дни не оплачены',
    'app/handlers/admin/users.py::_activate_user_subscription': 'активация админом: дни не оплачены',
    'app/cabinet/routes/subscription_modules/daily.py::toggle_subscription_pause': (
        'суточная пауза/возобновление: у суточных тарифов нет MONTH_PAID_PERIOD'
    ),
    'app/webapi/routes/miniapp.py::toggle_daily_subscription_pause_endpoint': (
        'суточная пауза/возобновление из Mini App: суточный тариф'
    ),
    'app/database/crud/subscription.py::resume_daily_subscription': 'суточное возобновление: суточный тариф',
    'app/handlers/subscription/tariff_purchase.py::confirm_daily_tariff_purchase': 'покупка суточного тарифа',
    'app/handlers/subscription/tariff_purchase.py::confirm_daily_tariff_switch': 'переход на суточный тариф',
    'app/services/subscription_auto_purchase_service.py::_auto_purchase_daily_tariff': 'автопокупка суточного тарифа',
    'app/database/crud/subscription.py::create_trial_subscription': 'триал: не оплачен, кандидатом сброса не бывает',
    'app/database/crud/subscription.py::activate_pending_trial_subscription': 'активация триала',
    'app/database/crud/subscription.py::create_pending_subscription': (
        'pending ещё не начал срок: якорь ставит activate_pending_subscription'
    ),
}


def _sets_term_dates(node: ast.AST) -> bool:
    for child in ast.walk(node):
        if not isinstance(child, ast.Assign | ast.AugAssign | ast.AnnAssign):
            continue
        targets = child.targets if isinstance(child, ast.Assign) else [child.target]
        for target in targets:
            if not isinstance(target, ast.Attribute):
                continue
            if target.attr == 'start_date':
                return True
            if target.attr == 'end_date':
                # Только движение ВПЕРЁД: `end_date = now` или `-= …` — не оплаченный срок.
                if isinstance(child, ast.AugAssign) and isinstance(child.op, ast.Add):
                    return True
                if isinstance(child.value, ast.BinOp) and isinstance(child.value.op, ast.Add):
                    return True
    return False


def _maintains_anchor(node: ast.AST) -> bool:
    for child in ast.walk(node):
        if not isinstance(child, ast.Call):
            continue
        func = child.func
        if isinstance(func, ast.Name) and (func.id in HELPERS or func.id == 'extend_subscription'):
            return True
        if isinstance(func, ast.Attribute) and func.attr in HELPERS:
            return True
    return False


def _iter_functions(tree: ast.AST, path: pathlib.Path):
    rel = path.relative_to(APP.parent).as_posix()

    def visit(node: ast.AST, stack: list[str]):
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef):
                yield f'{rel}::{".".join([*stack, child.name])}', child
                yield from visit(child, [*stack, child.name])
            elif isinstance(child, ast.ClassDef):
                yield from visit(child, [*stack, child.name])
            else:
                yield from visit(child, stack)

    yield from visit(tree, [])


def collect_offenders() -> set[str]:
    offenders = set()
    for path in sorted(APP.rglob('*.py')):
        for key, node in _iter_functions(ast.parse(path.read_text(encoding='utf-8')), path):
            if _sets_term_dates(node) and not _maintains_anchor(node):
                offenders.add(key)
    return offenders


def test_every_paid_term_moves_the_traffic_cycle_anchor():
    unexplained = sorted(collect_offenders() - set(KNOWN_NOT_PAID_TERM))
    assert not unexplained, (
        'Функции ставят start_date/двигают end_date, но не ведут якоря MONTH_PAID_PERIOD '
        '(advance_paid_period / restart_paid_period / CRUD extend_subscription):\n  ' + '\n  '.join(unexplained)
    )


def test_known_exceptions_still_exist():
    stale = sorted(set(KNOWN_NOT_PAID_TERM) - collect_offenders())
    assert not stale, 'Исключения больше не ставят даты мимо якоря — уберите их из списка:\n  ' + '\n  '.join(stale)


def test_detector_sees_the_paths_from_the_review():
    """Самопроверка: без помощника эти функции попали бы в нарушители."""
    expected = {
        'app/database/models.py::Subscription.extend_subscription',
        'app/handlers/subscription/purchase.py::confirm_purchase',
        'app/services/subscription_purchase_service.py::MiniAppSubscriptionPurchaseService.submit_purchase',
        'app/handlers/admin/users.py::admin_buy_subscription_execute',
        'app/database/crud/subscription.py::replace_subscription',
        'app/database/crud/subscription.py::_revive_paid_subscription',
        'app/database/crud/subscription.py::activate_pending_subscription',
        'app/cabinet/routes/subscription_modules/tariff_switch.py::switch_tariff',
        'app/webapi/routes/miniapp.py::switch_tariff_endpoint',
        'app/handlers/subscription/tariff_purchase.py::confirm_instant_switch',
    }
    seen = set()
    for path in sorted(APP.rglob('*.py')):
        for key, node in _iter_functions(ast.parse(path.read_text(encoding='utf-8')), path):
            if key in expected and _sets_term_dates(node):
                assert _maintains_anchor(node), key
                seen.add(key)
    assert seen == expected


def test_detector_flags_a_bare_assignment():
    tree = ast.parse('def f(sub, now, d):\n    sub.start_date = now\n    sub.end_date = now + d\n')
    function = tree.body[0]
    assert _sets_term_dates(function)
    assert not _maintains_anchor(function)
