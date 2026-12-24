"""Сценарий 7: розыгрыш — создание и публикация админом, билеты за реальные оплаты,
аннулирование при возврате, заморозка, живой розыгрыш и завершение."""

from __future__ import annotations

import time
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from e2e.tests.support import Cabinet, Stand, expect, pay, wait_until


ACCRUAL_SECONDS = 45


def _iso(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat().replace('+00:00', 'Z')


def _create_raffle(stand: Stand, *, accrual_seconds: int = ACCRUAL_SECONDS) -> tuple[dict[str, Any], datetime]:
    admin = stand.admin()
    now = datetime.now(UTC)
    ends = now + timedelta(seconds=accrual_seconds)
    raffle = expect(
        admin.post(
            '/admin/raffles',
            {
                'title_i18n': {'ru': f'E2E розыгрыш {now:%H%M%S}', 'en': 'E2E raffle'},
                # Окно начинается чуть позже «сейчас»: оплаты предыдущих сценариев в него не попадут.
                'accrual_starts_at': _iso(now + timedelta(seconds=2)),
                'accrual_ends_at': _iso(ends),
                'draw_at': _iso(now + timedelta(hours=2)),
                'profile_mode': 'none',
                'auto_freeze_minutes_before_draw': 0,
            },
        ),
        201,
    )
    raffle_id = raffle['id']
    expect(
        admin.put(
            f'/admin/raffles/{raffle_id}/thresholds',
            {'items': [{'min_amount_kopeks': 10_000, 'tickets': 1}, {'min_amount_kopeks': 30_000, 'tickets': 3}]},
        )
    )
    expect(admin.put(f'/admin/raffles/{raffle_id}/prizes', {'items': [{'title_i18n': {'ru': 'Приз'}, 'quantity': 1}]}))
    expect(admin.post(f'/admin/raffles/{raffle_id}/activate'))
    raffle = expect(admin.post(f'/admin/raffles/{raffle_id}/publish'))
    time.sleep(max(0.0, (now + timedelta(seconds=2.5) - datetime.now(UTC)).total_seconds()))
    return raffle, ends


def _tickets(cabinet: Cabinet, raffle_id: int) -> dict[str, Any]:
    return expect(cabinet.get(f'/raffles/{raffle_id}/tickets', params={'page': 1, 'limit': 50}))


def _active_count(cabinet: Cabinet, raffle_id: int) -> int:
    return int(_tickets(cabinet, raffle_id)['by_status'].get('active', 0))


def test_raffle_happy_path_with_refund(stand: Stand, catalog: dict[str, Any]) -> None:
    raffle, ends = _create_raffle(stand)
    raffle_id = raffle['id']
    admin = stand.admin()

    winner, refunded, small = stand.cabinet(), stand.cabinet(), stand.cabinet()
    for client in (winner, refunded, small):
        client.register_email()

    visible = expect(winner.get('/raffles'))
    assert any(item['id'] == raffle_id for item in visible), visible

    # Оплаты: 300 ₽ → 3 билета, 100 ₽ → 1 билет; платёж ниже порога билетов не даёт.
    pay(stand, winner, 'cashera', 30_000)
    refund_payment = pay(stand, refunded, 'cashera', 10_000)
    pay(stand, small, 'platega', 10_000)  # ровно порог: 1 билет
    wait_until(lambda: _active_count(winner, raffle_id) == 3, timeout=90, what='3 билета за 300 ₽')
    wait_until(lambda: _active_count(refunded, raffle_id) == 1, timeout=90, what='1 билет за 100 ₽')
    wait_until(lambda: _active_count(small, raffle_id) == 1, timeout=90, what='1 билет за 100 ₽ (Platega)')

    # Возврат провайдера аннулирует билеты этого платежа.
    expect(refund_payment.reverse(), 200)
    wait_until(lambda: _active_count(refunded, raffle_id) == 0, timeout=120, what='билет аннулирован после возврата')

    # Админская выдача — тоже не реальный платёж: билетов не даёт.
    stand.fund(small.user.id, 50_000)

    # Заморозка возможна только после конца окна начислений.
    early = admin.post(f'/admin/raffles/{raffle_id}/freeze')
    assert early.status_code == 409, early.text
    time.sleep(max(0.0, (ends - datetime.now(UTC)).total_seconds()) + 2)
    frozen = expect(admin.post(f'/admin/raffles/{raffle_id}/freeze'))
    assert frozen['entries_count'] == 4, frozen
    assert _active_count(small, raffle_id) == 1

    # Живой розыгрыш: номер называют вне системы, ведущий вводит его и фиксирует победителя.
    numbers = [item['live_number'] for item in _tickets(winner, raffle_id)['items'] if item['live_number']]
    assert len(numbers) == 3, numbers
    lookup = expect(admin.post(f'/admin/raffles/{raffle_id}/live/lookup', {'input': str(numbers[0])}))
    assert lookup['result'] == 'found', lookup
    detail = expect(admin.get(f'/admin/raffles/{raffle_id}'))
    prize_id = detail['prizes'][0]['id']
    expect(
        admin.post(f'/admin/raffles/{raffle_id}/live/winners', {'lookup_id': lookup['lookup_id'], 'prize_id': prize_id})
    )
    assert int(_tickets(winner, raffle_id)['by_status'].get('won', 0)) == 1
    again = expect(admin.post(f'/admin/raffles/{raffle_id}/live/lookup', {'input': str(numbers[0])}))
    assert again['result'] == 'ticket_already_won', again

    winners = expect(admin.get(f'/admin/raffles/{raffle_id}/winners'))
    items = winners['items'] if isinstance(winners, dict) else winners
    assert [w['user_id'] for w in items] == [winner.user.id], items

    # Завершение (carry_over_mode=burn по умолчанию): оставшиеся и выигравшие билеты сгорают.
    done = expect(admin.post(f'/admin/raffles/{raffle_id}/complete', {'carry_over_target_id': None}))
    assert done['status'] == 'completed', done
    assert done['burned'] == 4, done


BUG_2 = pytest.mark.xfail(
    strict=True,
    reason='BUG-2: возврат через provider_refunds (YooKassa, Heleket) не аннулирует билеты розыгрыша',
)


@pytest.mark.parametrize('provider', [pytest.param('yookassa', marks=BUG_2), pytest.param('heleket', marks=BUG_2)])
def test_raffle_tickets_annulled_by_provider_refund(stand: Stand, catalog: dict[str, Any], provider: str) -> None:
    raffle, _ = _create_raffle(stand, accrual_seconds=600)
    raffle_id = raffle['id']
    try:
        client = stand.cabinet()
        client.register_email()
        payment = pay(stand, client, provider, 10_000)
        wait_until(lambda: _active_count(client, raffle_id) == 1, timeout=90, what='билет за оплату')
        expect(payment.reverse(), 200)
        wait_until(lambda: stand.db.balance(client.user.id) == 0, what='возврат списан')
        # Аннулирование применяется циклом розыгрышей (RAFFLE_RECONCILE_INTERVAL_SECONDS=30).
        wait_until(
            lambda: _active_count(client, raffle_id) == 0,
            timeout=100,
            what=f'{provider}: билет аннулирован после возврата провайдера',
        )
    finally:
        expect(stand.admin().post(f'/admin/raffles/{raffle_id}/cancel'))
