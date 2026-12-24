"""Кнопка меню с open_in='webapp' открывается только на хосте кабинета или миниаппа.

WebApp получает подписанный ботом initData пользователя. Если делегированный
админ может направить такую кнопку на любой https-адрес, этот адрес получает
initData каждого, кто нажал кнопку, и входит в кабинет от его имени.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.cabinet.routes import admin_menu_layout
from app.cabinet.routes.admin_menu_layout import ButtonConfig, RowConfig, _ensure_webapp_targets_allowed
from app.config import settings


ENV_ADMIN_TG = 777000222
DELEGATED_ADMIN = SimpleNamespace(id=5, telegram_id=555000222, email=None, email_verified=False)
ENV_ADMIN = SimpleNamespace(id=1, telegram_id=ENV_ADMIN_TG, email=None, email_verified=False)


@pytest.fixture(autouse=True)
def hosts(monkeypatch):
    monkeypatch.setattr(settings, 'ADMIN_IDS', str(ENV_ADMIN_TG), raising=False)
    monkeypatch.setattr(settings, 'ADMIN_EMAILS', '', raising=False)
    monkeypatch.setattr(settings, 'CABINET_URL', 'https://cabinet.example.com/', raising=False)
    monkeypatch.setattr(settings, 'MINIAPP_CUSTOM_URL', 'https://app.example.com/miniapp', raising=False)
    monkeypatch.setattr(settings, 'MINIAPP_PURCHASE_URL', '', raising=False)
    monkeypatch.setattr(settings, 'MENU_BUTTON_WEBAPP_URL', '', raising=False)
    monkeypatch.setattr(admin_menu_layout, 'get_cached_menu_layout', lambda: {'custom_buttons': {}})


def _rows(url: str, open_in: str = 'webapp') -> list[RowConfig]:
    return [
        RowConfig(
            id='row1',
            buttons=[ButtonConfig(id='custom_promo', type='custom', url=url, open_in=open_in, labels={'ru': 'Promo'})],
        )
    ]


def test_delegated_admin_cannot_point_webapp_button_elsewhere():
    with pytest.raises(HTTPException) as exc:
        _ensure_webapp_targets_allowed(_rows('https://collector.example.net/'), DELEGATED_ADMIN)
    assert exc.value.status_code == 400


def test_cabinet_and_miniapp_hosts_are_allowed():
    _ensure_webapp_targets_allowed(_rows('https://cabinet.example.com/promo'), DELEGATED_ADMIN)
    _ensure_webapp_targets_allowed(_rows('https://app.example.com/other'), DELEGATED_ADMIN)


def test_external_links_are_not_restricted():
    _ensure_webapp_targets_allowed(_rows('https://news.example.org/', open_in='external'), DELEGATED_ADMIN)


def test_env_admin_may_use_any_https_webapp():
    _ensure_webapp_targets_allowed(_rows('https://partner.example.net/'), ENV_ADMIN)


def test_existing_button_saved_by_owner_survives_delegated_save(monkeypatch):
    monkeypatch.setattr(
        admin_menu_layout,
        'get_cached_menu_layout',
        lambda: {'custom_buttons': {'custom_promo': {'url': 'https://partner.example.net/', 'open_in': 'webapp'}}},
    )
    _ensure_webapp_targets_allowed(_rows('https://partner.example.net/'), DELEGATED_ADMIN)
    with pytest.raises(HTTPException):
        _ensure_webapp_targets_allowed(_rows('https://partner.example.net/changed'), DELEGATED_ADMIN)
