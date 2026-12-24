"""Конец прежних входов в аккаунт и передача аккаунта владельцу почты.

Входы в кабинет живут в трёх местах: JWT доступа и обновления, строки
``CabinetRefreshToken`` и одноразовые входы из покупок на лендинге
(``GuestPurchase.auto_login_token`` и пароль на странице покупки). Счётчик
``User.cabinet_auth_version`` зашит в каждый выданный токен: увеличенный счётчик
гасит их все сразу, включая выданные по чтению, сделанному до блокировки строки.

Передача аккаунта — случай, когда адрес подтверждает владелец ящика, а аккаунтом
до этого пользовался тот, кто адрес только ввёл. Тому, кто адрес ввёл, после
передачи не остаётся ни входа, ни пригласившего, ни ссылки подписки.
"""

from datetime import UTC, datetime

import structlog
from sqlalchemy import delete, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.cabinet.auth.jwt_handler import current_auth_version
from app.config import settings
from app.database.models import CabinetRefreshToken, GuestPurchase, ReferralEarning, Subscription, User


logger = structlog.get_logger(__name__)

_REFERRAL_REGISTRATION_PENDING = 'referral_registration_pending'


async def lock_user_row(db: AsyncSession, user_id: int) -> User | None:
    """Строка пользователя под FOR UPDATE, значения перечитаны из базы."""
    result = await db.execute(
        select(User).where(User.id == user_id).with_for_update().execution_options(populate_existing=True)
    )
    return result.scalars().first()


async def end_cabinet_sessions(db: AsyncSession, user: User) -> None:
    """Все входы в кабинет, выданные до этого момента, перестают действовать. Без commit.

    Новый вход нужно выдавать уже после этого вызова: он получит новый счётчик.
    """
    user.cabinet_auth_version = current_auth_version(user) + 1
    await db.execute(
        update(CabinetRefreshToken)
        .where(CabinetRefreshToken.user_id == user.id, CabinetRefreshToken.revoked_at.is_(None))
        .values(revoked_at=datetime.now(UTC))
    )
    # Страница покупки больше не отдаёт ни автовход, ни пароль этого аккаунта.
    await db.execute(
        update(GuestPurchase)
        .where(
            GuestPurchase.user_id == user.id,
            or_(GuestPurchase.auto_login_token.is_not(None), GuestPurchase.cabinet_password.is_not(None)),
        )
        .values(auto_login_token=None, cabinet_password=None)
    )
    # Незавершённая смена адреса была начата прежним входом.
    user.email_change_new = None
    user.email_change_code = None
    user.email_change_expires = None


async def hand_over_to_email_owner(db: AsyncSession, user: User, *, keep_password: bool = False) -> None:
    """Передать аккаунт владельцу подтверждённого сейчас адреса. Без commit.

    Прежние входы гаснут, пароль снимается (кроме сброса пароля, где новый пароль
    задаёт сам владелец ящика), а пригласивший и кампания, записанные до
    подтверждения, снимаются: их выбирал не владелец адреса. Ссылки подписок
    меняет ``rotate_subscription_links`` уже после commit.
    """
    if not keep_password:
        user.password_hash = None
    user.email_verification_token = None
    user.email_verification_expires = None
    user.password_reset_token = None
    user.password_reset_expires = None
    await end_cabinet_sessions(db, user)
    user.referred_by_id = None
    user.pending_campaign_slug = None
    await db.execute(
        delete(ReferralEarning).where(
            ReferralEarning.referral_id == user.id,
            ReferralEarning.reason == _REFERRAL_REGISTRATION_PENDING,
        )
    )


async def rotate_subscription_links(db: AsyncSession, user_id: int) -> None:
    """Выдать подпискам аккаунта новые ссылки после передачи аккаунта. Never raises.

    Вызывать после commit передачи. Прежние ссылки перестают работать: их видел
    тот, кто пользовался аккаунтом до подтверждения адреса.
    """
    try:
        from app.services.panel_sync import rotate_subscription_link
        from app.services.subscription_service import SubscriptionService

        user = (await db.execute(select(User).where(User.id == user_id))).scalars().first()
        if user is None:
            return
        subscriptions = (await db.execute(select(Subscription).where(Subscription.user_id == user_id))).scalars().all()
        multi_tariff = settings.is_multi_tariff_enabled()
        targets: list[tuple[Subscription, int]] = []
        seen: set[int] = set()
        for subscription in subscriptions:
            panel_user_id = subscription.remnawave_id or (None if multi_tariff else user.remnawave_id)
            if not panel_user_id or panel_user_id in seen:
                continue
            seen.add(panel_user_id)
            targets.append((subscription, panel_user_id))
        if not targets:
            return

        service = SubscriptionService()
        if not service.is_configured:
            logger.warning('Subscription links were not rotated: panel is not configured', user_id=user_id)
            return
        async with service.get_api_client() as api:
            for subscription, panel_user_id in targets:
                try:
                    rotated = await rotate_subscription_link(api, subscription, panel_user_id=panel_user_id)
                except Exception as error:
                    logger.warning(
                        'Failed to rotate subscription link after account handover',
                        user_id=user_id,
                        subscription_id=subscription.id,
                        error=str(error),
                    )
                    continue
                if not rotated:
                    logger.warning(
                        'Panel returned no subscription link after rotation',
                        user_id=user_id,
                        subscription_id=subscription.id,
                    )
        await db.commit()
    except Exception as error:
        logger.warning('Failed to rotate subscription links after account handover', user_id=user_id, error=str(error))
        try:
            await db.rollback()
        except Exception:
            # Соединение уже потеряно: исходная ошибка записана выше.
            pass
