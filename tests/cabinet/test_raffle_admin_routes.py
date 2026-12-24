"""Админ-API розыгрышей: права на каждый эндпоинт, ПДн только с raffle:pii, выгрузка."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from sqlalchemy import func, select

from app.cabinet.routes import admin_raffles as routes
from app.cabinet.schemas.raffles import RafflePatchRequest, ThresholdsRequest
from app.database.models import RaffleDrawEvent, RaffleParticipantProfile
from app.services.permission_service import PERMISSION_REGISTRY, PermissionService
from app.services.raffle import export
from app.services.rbac_bootstrap_service import _PRESET_ROLES
from tests.cabinet._raffle_fixtures import TABLES, add_user, make_raffle, make_request, pay, required_permissions
from tests.fixtures.sqlite_memory import memory_session


ADMIN = SimpleNamespace(id=1, language='ru')

EXPECTED_PERMISSIONS = {
    'list_raffles': {'raffle:read'},
    'create_raffle': {'raffle:edit'},
    'raffles_history': {'raffle:read'},
    'upload_banner': {'raffle:edit'},
    'get_raffle': {'raffle:read'},
    'patch_raffle': {'raffle:edit'},
    'publish_raffle': {'raffle:edit'},
    'unpublish_raffle': {'raffle:edit'},
    'activate_raffle': {'raffle:edit'},
    'cancel_raffle': {'raffle:edit'},
    'complete_raffle': {'raffle:edit'},
    'put_thresholds': {'raffle:edit'},
    'put_prizes': {'raffle:edit'},
    'put_notifications': {'raffle:edit'},
    'send_notification_test': {'raffle:edit'},
    'list_participants': {'raffle:read'},
    'list_accruals': {'raffle:read'},
    'annul_accrual': {'raffle:edit'},
    'raffle_stats': {'raffle:read'},
    'export_raffle': {'raffle:pii'},
    'freeze_raffle': {'raffle:draw'},
    'unfreeze_raffle': {'raffle:draw'},
    'live_state': {'raffle:draw'},
    'live_lookup': {'raffle:draw'},
    'live_contacts': {'raffle:draw', 'raffle:pii'},
    'live_profile_link': {'raffle:pii', 'users:read'},
    'live_fix_winner': {'raffle:draw'},
    'live_revoke_winner': {'raffle:draw'},
    'list_winners': {'raffle:read'},
    'patch_handover': {'raffle:edit'},
    'draw_log': {'raffle:read'},
}


@pytest.mark.parametrize(('name', 'expected'), sorted(EXPECTED_PERMISSIONS.items()))
def test_endpoint_requires_permission(name, expected):
    assert required_permissions(getattr(routes, name)) == expected


def test_every_admin_route_is_covered_by_the_permission_table():
    endpoints = {route.endpoint.__name__ for route in routes.router.routes}
    assert endpoints == set(EXPECTED_PERMISSIONS)


def test_registry_and_presets():
    assert PERMISSION_REGISTRY['raffle'] == ['read', 'edit', 'draw', 'pii']
    roles = {role['name']: set(role['permissions']) for role in _PRESET_ROLES}
    assert 'raffle:*' in roles['Admin']
    # Маркетологу draw и pii по умолчанию не выдаются (решение владельца №16).
    assert {p for p in roles['Marketer'] if p.startswith('raffle:')} == {'raffle:read', 'raffle:edit'}


async def _seed(db):
    await add_user(db, 1)
    await add_user(db, 2, email='two@example.com')
    raffle = await make_raffle(db, admin_id=1, ended=False)
    await pay(db, raffle, 2, 100000)
    db.add(RaffleParticipantProfile(user_id=2, last_name='Иванов', first_name='Иван', phone='+79991234567'))
    await db.commit()
    return raffle.id


def _allow_pii(monkeypatch, allowed: bool):
    async def fake_check(db, user, permission, **kw):
        return (allowed if permission == 'raffle:pii' else True), 'test'

    monkeypatch.setattr(PermissionService, 'check_permission', staticmethod(fake_check))


def _capture_audit(monkeypatch) -> list[dict]:
    """Журнал админов (BigInteger PK) в SQLite не вставляется — фиксируем вызовы."""
    calls: list[dict] = []

    async def fake_log(db, **kw):
        calls.append(kw)

    monkeypatch.setattr(PermissionService, 'log_action', staticmethod(fake_log))
    return calls


@pytest.mark.asyncio
async def test_participants_hide_profile_without_pii(monkeypatch):
    async with memory_session(monkeypatch, TABLES) as db:
        raffle_id = await _seed(db)
        _allow_pii(monkeypatch, False)
        result = await routes.list_participants(
            raffle_id,
            make_request('GET'),
            q=None,
            status_filter=None,
            has_profile=None,
            page=1,
            limit=50,
            admin=ADMIN,
            db=db,
        )
        item = result['items'][0]
        assert item['user_id'] == 2 and item['tickets_total'] == 5 and item['has_profile'] is True
        assert not {'profile', 'contact_links', 'username'} & set(item)
        assert 'Иван' not in str(result) and '+7999' not in str(result)
        assert await db.scalar(select(func.count(RaffleDrawEvent.id))) == 0


@pytest.mark.asyncio
async def test_participants_with_pii_are_logged(monkeypatch):
    async with memory_session(monkeypatch, TABLES) as db:
        raffle_id = await _seed(db)
        _allow_pii(monkeypatch, True)
        audit = _capture_audit(monkeypatch)
        result = await routes.list_participants(
            raffle_id,
            make_request('GET'),
            q=None,
            status_filter=None,
            has_profile=True,
            page=1,
            limit=50,
            admin=ADMIN,
            db=db,
        )
        item = result['items'][0]
        assert item['profile']['last_name'] == 'Иванов'
        assert item['contact_links']['phone'] == 'tel:+79991234567'
        actions = (await db.execute(select(RaffleDrawEvent.action))).scalars().all()
        assert actions == ['participants_contacts']
        assert [(c['action'], c['resource_type']) for c in audit] == [('raffle:pii', 'raffle')]


@pytest.mark.asyncio
async def test_export_csv_and_xlsx_are_sanitized(monkeypatch):
    import io

    from openpyxl import load_workbook

    async with memory_session(monkeypatch, TABLES) as db:
        raffle_id = await _seed(db)
        audit = _capture_audit(monkeypatch)
        content, rows = await export.export_file(db, raffle_id, 'participants', fmt='csv', lang='ru')
        assert rows == 1
        # Ячейка, начинающаяся с «+», экранируется от формул.
        assert "'+79991234567" in content

        data, rows = await export.export_file(db, raffle_id, 'participants', fmt='xlsx', lang='ru')
        sheet = load_workbook(io.BytesIO(data)).active
        values = [cell.value for row in sheet.iter_rows() for cell in row]
        # В XLSX формулой бывает только «=…»: телефон остаётся как есть, строкой.
        assert sheet.title == 'participants' and '+79991234567' in values and 'Иванов' in values
        assert all(cell.data_type != 'f' for row in sheet.iter_rows() for cell in row)

        response = await routes.export_raffle(
            raffle_id, make_request('GET'), kind='tickets', fmt='xlsx', admin=ADMIN, db=db
        )
        assert response.media_type.endswith('spreadsheetml.sheet')
        assert response.headers['content-disposition'].endswith('.xlsx"')
        response = await routes.export_raffle(
            raffle_id, make_request('GET'), kind='tickets', fmt='csv', admin=ADMIN, db=db
        )
        assert response.media_type == 'text/csv'
        actions = (await db.execute(select(RaffleDrawEvent.action))).scalars().all()
        assert actions == ['export', 'export']
        assert [c['details']['format'] for c in audit] == ['xlsx', 'csv']
        with pytest.raises(HTTPException) as error:
            await routes.export_raffle(raffle_id, make_request('GET'), kind='tickets', fmt='pdf', admin=ADMIN, db=db)
        assert error.value.detail['code'] == 'invalid_export_format'


def test_xlsx_formula_and_control_characters_are_neutralized():
    import io

    from openpyxl import load_workbook

    data = export.to_xlsx(['a'], [['=1+1'], ['@cmd'], ['+79991234567'], ['-5'], ['ok\x07bell'], [5]], sheet_title='t')
    sheet = load_workbook(io.BytesIO(data)).active
    cells = [row[0] for row in sheet.iter_rows()]
    assert [c.value for c in cells] == ['a', "'=1+1", '@cmd', '+79991234567', '-5', 'okbell', 5]
    assert [c.data_type for c in cells[:-1]] == ['s'] * 6


@pytest.mark.asyncio
async def test_publish_after_pause_requires_catch_up_choice(monkeypatch):
    from datetime import UTC, datetime, timedelta

    from app.cabinet.schemas.raffles import PublishRequest
    from app.database.models import Raffle, Transaction

    async with memory_session(monkeypatch, TABLES) as db:
        await add_user(db, 1)
        await add_user(db, 2)
        raffle = await make_raffle(db, admin_id=1, ended=False)
        raffle_id = raffle.id
        await routes.unpublish_raffle(raffle_id, admin=ADMIN, db=db)
        (await db.get(Raffle, raffle_id)).unpublished_at = datetime.now(UTC) - timedelta(hours=1)
        db.add(
            Transaction(
                user_id=2,
                type='deposit',
                amount_kopeks=100000,
                payment_method='yookassa',
                external_id='paused-1',
                is_completed=True,
                created_at=datetime.now(UTC) - timedelta(minutes=10),
                completed_at=datetime.now(UTC) - timedelta(minutes=10),
            )
        )
        await db.commit()
        await db.refresh(await db.get(Raffle, raffle_id))  # onupdate updated_at истёк после commit
        detail = await routes.get_raffle(raffle_id, admin=ADMIN, db=db)
        assert detail['unpublished_at'] is not None and detail['missed_while_unpublished'] == 1
        with pytest.raises(HTTPException) as error:
            await routes.publish_raffle(raffle_id, payload=None, admin=ADMIN, db=db)
        assert error.value.status_code == 409
        assert error.value.detail['code'] == 'catch_up_choice_required'
        assert error.value.detail['missed_payments'] == 1
        detail = await routes.publish_raffle(
            raffle_id, payload=PublishRequest(catch_up_missed=False), admin=ADMIN, db=db
        )
        assert detail['is_published'] and len(detail['accrual_gaps']) == 1
        assert (await db.get(Raffle, raffle_id)).unpublished_at is None


@pytest.mark.asyncio
async def test_patch_version_conflict_and_thresholds_validation(monkeypatch):
    async with memory_session(monkeypatch, TABLES) as db:
        raffle_id = await _seed(db)
        detail = await routes.get_raffle(raffle_id, admin=ADMIN, db=db)
        with pytest.raises(HTTPException) as error:
            await routes.patch_raffle(
                raffle_id,
                RafflePatchRequest(version=detail['version'] - 1, stream_url='https://x.example'),
                admin=ADMIN,
                db=db,
            )
        assert error.value.status_code == 409 and error.value.detail['code'] == 'version_mismatch'

        updated = await routes.patch_raffle(
            raffle_id, RafflePatchRequest(version=detail['version'], stream_url='https://x.example'), admin=ADMIN, db=db
        )
        assert updated['stream_url'] == 'https://x.example' and updated['version'] == detail['version'] + 1

        with pytest.raises(HTTPException) as error:
            await routes.put_thresholds(
                raffle_id,
                ThresholdsRequest(
                    items=[{'min_amount_kopeks': 100, 'tickets': 1}, {'min_amount_kopeks': 100, 'tickets': 2}]
                ),
                admin=ADMIN,
                db=db,
            )
        assert error.value.status_code == 422 and error.value.detail['code'] == 'duplicate_threshold_amount'


@pytest.mark.asyncio
async def test_naive_dates_are_read_in_raffle_timezone(monkeypatch):
    from datetime import datetime

    from app.cabinet.schemas.raffles import RaffleCreateRequest

    async with memory_session(monkeypatch, TABLES) as db:
        await add_user(db, 1)
        created = await routes.create_raffle(
            RaffleCreateRequest(
                title_i18n={'ru': 'R'},
                accrual_starts_at=datetime(2027, 1, 1, 0, 0),
                accrual_ends_at=datetime(2027, 1, 10, 0, 0),
                draw_at=datetime(2027, 1, 10, 20, 0),
                timezone='Europe/Moscow',
            ),
            admin=ADMIN,
            db=db,
        )
        assert created['timezone'] == 'Europe/Moscow'
        assert created['accrual_starts_at'].hour == 21  # 00:00 MSK = 21:00 UTC накануне
        assert created['status'] == 'draft'
        assert len(created['notification_rules']) == 9
