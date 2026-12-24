"""Юридическая страница «Согласие на ПДн (розыгрыши)»: маршруты, права, санитизация HTML."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.cabinet.routes import admin_legal_pages as routes
from app.database.models import RafflePdConsentPage
from app.services.raffle import consent_page
from tests.cabinet._raffle_fixtures import required_permissions
from tests.fixtures.sqlite_memory import memory_session


ADMIN = SimpleNamespace(id=1, language='ru')


def test_routes_registered_with_info_pages_permissions(registered_paths):
    assert '/cabinet/admin/legal-pages/raffle-pd-consent' in registered_paths
    assert required_permissions(routes.get_raffle_pd_consent_admin) == {'info_pages:read'}
    assert required_permissions(routes.update_raffle_pd_consent_admin) == {'info_pages:edit'}


@pytest.mark.asyncio
async def test_update_sanitizes_and_round_trips(monkeypatch):
    monkeypatch.setattr(routes, '_available_languages', lambda: ['ru', 'en'])
    async with memory_session(monkeypatch, [RafflePdConsentPage.__table__]) as db:
        request = routes.RafflePdConsentUpdateRequest(
            items=[
                routes.LegalDocumentItemUpdate(
                    language='ru', content='<p>Согласие</p><script>alert(1)</script>', is_enabled=True
                ),
                routes.LegalDocumentItemUpdate(language='en', content='<p>Consent</p>', is_enabled=False),
            ]
        )
        result = await routes.update_raffle_pd_consent_admin(request, admin=ADMIN, db=db)
        items = {item.language: item for item in result.items}
        assert items['ru'].content == '<p>Согласие</p>' and items['ru'].is_enabled
        assert not items['en'].is_enabled
        assert await consent_page.consent_html(db, 'ru') == '<p>Согласие</p>'

        again = await routes.get_raffle_pd_consent_admin(admin=ADMIN, db=db)
        assert [item.language for item in again.items] == ['ru', 'en']

        too_long = routes.RafflePdConsentUpdateRequest(
            items=[routes.LegalDocumentItemUpdate(language='ru', content='<p>' + 'x' * 20001 + '</p>')]
        )
        with pytest.raises(HTTPException) as error:
            await routes.update_raffle_pd_consent_admin(too_long, admin=ADMIN, db=db)
        assert error.value.detail['code'] == 'content_too_long'
