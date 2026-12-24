"""Текст согласия на обработку ПДн для анкеты розыгрышей — юридическая страница.

Один текст на все розыгрыши (решение владельца №12), по языкам, редактируется в
админке юридических страниц (``/cabinet/admin/legal-pages/raffle-pd-consent``).
Страница пуста или выключена → кабинет и бот показывают текст из локали
(``RAFFLE_PD_CONSENT_DEFAULT``). Поле розыгрыша ``pd_consent_text_i18n`` больше
не используется (оставлено в схеме для совместимости).
"""

from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database.models import RafflePdConsentPage


def _lang(language: str | None) -> str:
    return (language or '').strip().lower().split('-', 1)[0]


async def get_page(db: AsyncSession, language: str) -> RafflePdConsentPage | None:
    return await db.scalar(select(RafflePdConsentPage).where(RafflePdConsentPage.language == _lang(language)))


async def upsert_page(db: AsyncSession, language: str, content: str, *, is_enabled: bool) -> RafflePdConsentPage:
    """Создаёт или меняет страницу языка. Без commit."""
    page = await get_page(db, language)
    if page is None:
        page = RafflePdConsentPage(language=_lang(language), content=content or '', is_enabled=bool(is_enabled))
        db.add(page)
    else:
        page.content = content or ''
        page.is_enabled = bool(is_enabled)
        page.updated_at = datetime.now(UTC)
    await db.flush()
    return page


async def consent_html(db: AsyncSession, language: str | None) -> str | None:
    """HTML согласия на языке пользователя, иначе на языке по умолчанию; ``None`` — текст из локали."""
    from app.config import settings

    for lang in dict.fromkeys((_lang(language), _lang(settings.DEFAULT_LANGUAGE))):
        if not lang:
            continue
        page = await get_page(db, lang)
        if page is not None and page.is_enabled and (page.content or '').strip():
            return page.content
    return None
