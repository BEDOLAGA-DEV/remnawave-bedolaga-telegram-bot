"""Сторож: каждое оплаченное продление ведёт цикл MONTH_PAID_PERIOD одинаково.

Обычное оплаченное продление идёт через CRUD ``extend_subscription(paid_period=True)``:
двигает якоря цикла и подтягивает обновление управляемой квоты
(``align_managed_paid_period_refresh``). Рекуррентные шлюзы (Lava, Platega,
Cashera, CisPay) продлевают методом модели ``Subscription.extend_subscription``:
якоря он двигает сам, а обновление квоты раньше не подтягивалось — продление
истёкшей подписки автосписанием оставляло остаток прошлого цикла до следующей
границы (найдено 2026-12-24).

Сторож не список путей, а перечисление по AST всего ``app/``:

* любой вызов CRUD ``extend_subscription(db, ...)`` передаёт ``paid_period=True``
  (или выражение — решение принято явно) или стоит в ``NOT_PAID`` с причиной (бонусы, призы, дни от админа);
* любая функция, зовущая метод модели ``.extend_subscription(...)``, зовёт там же
  ``align_managed_paid_period_refresh`` и ``stage_paid_base_grant``.
"""

from __future__ import annotations

import ast
import importlib.util
import pathlib


HERE = pathlib.Path(__file__).resolve().parent
APP = HERE.parents[1] / 'app'

_spec = importlib.util.spec_from_file_location('paid_term_guard', HERE / 'test_paid_term_moves_traffic_cycle_anchor.py')
_guard = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_guard)

#: Вызовы CRUD-продления без оплаченного срока: якоря цикла не двигают — с причиной.
NOT_PAID: dict[str, str] = {
    'app/cabinet/routes/admin_bulk_actions.py::_do_extend_subscription': 'массовое продление админом: дни не оплачены',
    'app/cabinet/routes/admin_users.py::update_user_subscription': 'правка срока админом в кабинете',
    'app/handlers/admin/users.py::_extend_subscription_by_days': 'дни от админа в боте',
    'app/services/campaign_service.py::AdvertisingCampaignService._apply_subscription_bonus': 'бонус кампании',
    'app/services/campaign_service.py::AdvertisingCampaignService._apply_tariff_bonus': 'бонус кампании',
    'app/services/contests/attempt_service.py::ContestAttemptService._award_prize': 'приз конкурса',
    'app/services/coupon_service.py::_grant_subscription_days': 'дни по купону',
    'app/services/promocode_service.py::PromoCodeService._apply_promocode_effects': 'дни по промокоду',
    'app/services/referral_reward_service.py::grant_reward_days': 'реферальная награда',
    'app/services/wheel_service.py::FortuneWheelService._apply_prize': 'приз колеса',
    'app/webapi/routes/subscriptions.py::extend_subscription_endpoint': 'внешний API админа: оплату не видит',
}

#: Рекуррентные шлюзы, продлевающие методом модели (самопроверка детектора).
RECURRENT_MODEL_METHOD_PATHS = {
    'app/services/payment/lava.py::LavaPaymentMixin.process_lava_subscription_callback',
    'app/services/payment/platega.py::PlategaPaymentMixin.process_platega_subscription_callback',
    'app/services/payment/cashera.py::CasheraPaymentMixin._apply_cashera_charge',
    'app/services/cispay_recurrent_service.py::process_cispay_subscription_charge',
}


def _own_calls(function: ast.AST):
    """Вызовы в теле функции, без вложенных функций (у них свой ключ)."""
    stack = list(ast.iter_child_nodes(function))
    while stack:
        node = stack.pop()
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda):
            continue
        if isinstance(node, ast.Call):
            yield node
        stack.extend(ast.iter_child_nodes(node))


def _is_crud_extend(call: ast.Call) -> bool:
    return isinstance(call.func, ast.Name) and call.func.id == 'extend_subscription'


def _is_model_extend(call: ast.Call) -> bool:
    func = call.func
    return (
        isinstance(func, ast.Attribute)
        and func.attr == 'extend_subscription'
        and not (isinstance(func.value, ast.Name) and func.value.id in {'sub_crud', 'crud', 'subscription_crud'})
    )


def _passes_paid_period(call: ast.Call) -> bool:
    """``paid_period=True`` или выражение (``final_price > 0``): решение принято явно."""
    return any(
        keyword.arg == 'paid_period' and not (isinstance(keyword.value, ast.Constant) and not keyword.value.value)
        for keyword in call.keywords
    )


def _calls(function: ast.AST, name: str) -> bool:
    for call in _own_calls(function):
        func = call.func
        if (isinstance(func, ast.Name) and func.id == name) or (isinstance(func, ast.Attribute) and func.attr == name):
            return True
    return False


def _functions():
    for path in sorted(APP.rglob('*.py')):
        yield from _guard._iter_functions(ast.parse(path.read_text(encoding='utf-8')), path)


def _crud_callers() -> tuple[set[str], set[str]]:
    paid, unpaid = set(), set()
    for key, node in _functions():
        for call in _own_calls(node):
            if _is_crud_extend(call):
                (paid if _passes_paid_period(call) else unpaid).add(key)
    return paid, unpaid


def _model_method_callers() -> dict[str, ast.AST]:
    return {
        key: node
        for key, node in _functions()
        if not key.startswith('app/database/models.py::') and any(_is_model_extend(c) for c in _own_calls(node))
    }


def test_every_crud_renewal_says_whether_the_term_is_paid():
    _, unpaid = _crud_callers()
    unexplained = sorted(unpaid - set(NOT_PAID))
    assert not unexplained, (
        'CRUD extend_subscription без paid_period=True: оплаченный срок не сдвинет цикл MONTH_PAID_PERIOD. '
        'Передайте paid_period=True или добавьте функцию в NOT_PAID с причиной:\n  ' + '\n  '.join(unexplained)
    )


def test_not_paid_list_is_current():
    _, unpaid = _crud_callers()
    stale = sorted(set(NOT_PAID) - unpaid)
    assert not stale, 'Эти функции больше не продлевают без paid_period — уберите из NOT_PAID:\n  ' + '\n  '.join(stale)


def test_recurrent_model_method_renewals_pull_the_managed_refresh():
    missing = []
    for key, node in _model_method_callers().items():
        for helper in ('align_managed_paid_period_refresh', 'stage_collected_payment_grant'):
            if not _calls(node, helper):
                missing.append(f'{key}: нет {helper}')
    assert not missing, (
        'Рекуррентное продление методом модели ведёт себя не как оплаченное CRUD-продление:\n  '
        + '\n  '.join(sorted(missing))
    )


def test_detector_sees_every_recurrent_gateway():
    assert set(_model_method_callers()) == RECURRENT_MODEL_METHOD_PATHS


def test_crud_extension_pulls_the_managed_refresh_itself():
    crud = APP / 'database/crud/subscription.py'
    nodes = dict(_guard._iter_functions(ast.parse(crud.read_text(encoding='utf-8')), crud))
    assert _calls(nodes['app/database/crud/subscription.py::extend_subscription'], 'align_managed_paid_period_refresh')


def test_paid_renewal_paths_are_enumerated():
    """Самопроверка: известные оплаченные продления видны детектору как оплаченные."""
    paid, _ = _crud_callers()
    expected = {
        'app/services/monitoring_service.py::MonitoringService._process_autopayments',
        'app/services/payhot_recurrent_service.py::_grant',
        'app/services/cispay_recurrent_service.py::process_cispay_subscription_charge',
        'app/services/subscription_renewal_service.py::SubscriptionRenewalService.finalize',
        'app/services/subscription_auto_purchase_service.py::_auto_extend_subscription',
        'app/services/subscription_auto_purchase_service.py::_try_auto_extend_expired_after_topup',
    }
    assert expected <= paid, sorted(expected - paid)
