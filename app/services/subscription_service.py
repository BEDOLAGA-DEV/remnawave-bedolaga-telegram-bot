import asyncio
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Literal

import structlog
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.database.crud.server_squad import get_all_server_squads
from app.database.crud.user import get_user_by_id
from app.database.models import Subscription, SubscriptionStatus, User
from app.external.remnawave_api import (
    RemnaWaveAPI,
    RemnaWaveAPIError,
    RemnaWaveUser,
    is_user_not_found_error,
)

# Правила поля стратегии живут в пакете синхронизации; имя оставлено здесь для
# внешнего кода, который импортировал его из сервиса.
from app.services.panel_sync import (
    PanelIdentity,
    build_panel_payload,
    get_traffic_reset_strategy as get_traffic_reset_strategy,  # noqa: PLC0414
    is_subscription_live,
    link_subscription_panel_identity,
    panel_date_is_closing,
    panel_id_is_free_for,
    patch_panel_account,
    push_subscription,
    resolve_panel_user_tag,
)
from app.services.panel_sync.writer import DeviceLimitReconciliationError
from app.utils.subscription_utils import (
    resolve_hwid_device_limit_for_payload,
)


logger = structlog.get_logger(__name__)


@dataclass
class PropagateSquadsResult:
    """Результат применения скводов тарифа к подпискам."""

    total: int = 0
    synced: int = 0
    failed_ids: list[int] = field(default_factory=list)


@dataclass(frozen=True)
class SubscriptionReissueResult:
    subscription_url: str
    devices_reset: bool


class SubscriptionService:
    def __init__(self):
        self._config_error: str | None = None
        self.api: RemnaWaveAPI | None = None
        self._last_config_signature: tuple[str, ...] | None = None

        self._refresh_configuration()

    def _refresh_configuration(self) -> None:
        auth_params = settings.get_remnawave_auth_params()
        base_url = (auth_params.get('base_url') or '').strip()
        api_key = (auth_params.get('api_key') or '').strip()
        secret_key = (auth_params.get('secret_key') or '').strip() or None
        username = (auth_params.get('username') or '').strip() or None
        password = (auth_params.get('password') or '').strip() or None
        caddy_token = (auth_params.get('caddy_token') or '').strip() or None
        auth_type = (auth_params.get('auth_type') or 'api_key').strip()

        config_signature = (
            base_url,
            api_key,
            secret_key or '',
            username or '',
            password or '',
            caddy_token or '',
            auth_type,
        )

        if config_signature == self._last_config_signature:
            return

        if not base_url:
            self._config_error = 'REMNAWAVE_API_URL не настроен'
            self.api = None
        elif not api_key:
            self._config_error = 'REMNAWAVE_API_KEY не настроен'
            self.api = None
        else:
            self._config_error = None
            self.api = RemnaWaveAPI(
                base_url=base_url,
                api_key=api_key,
                secret_key=secret_key,
                username=username,
                password=password,
                caddy_token=caddy_token,
                auth_type=auth_type,
            )

        if self._config_error:
            logger.warning(
                'RemnaWave API недоступен. Подписочный сервис будет работать в оффлайн-режиме.',
                config_error=self._config_error,
            )

        self._last_config_signature = config_signature

    @staticmethod
    def _resolve_user_tag(subscription: Subscription) -> str | None:
        # Тег тарифа побеждает, иначе общие TRIAL/PAID из настроек (panel_sync.tags).
        return resolve_panel_user_tag(subscription)

    @property
    def is_configured(self) -> bool:
        return self._config_error is None

    @property
    def configuration_error(self) -> str | None:
        return self._config_error

    def _ensure_configured(self) -> None:
        self._refresh_configuration()
        if not self.api or not self.is_configured:
            raise RemnaWaveAPIError(self._config_error or 'RemnaWave API не настроен')

    @asynccontextmanager
    async def get_api_client(self):
        self._ensure_configured()
        assert self.api is not None
        async with self.api as api:
            yield api

    async def sync_remnawave_user(
        self,
        db: AsyncSession,
        subscription: Subscription,
        *,
        reset_traffic: bool = False,
        reset_reason: str | None = None,
    ) -> RemnaWaveUser | None:
        """Создать пользователя панели или обновить — по тому, известен ли панели его id.

        В мультитарифе id панели живёт у подписки, вне его — у пользователя (аккаунт в
        панели один на человека). Нет id — create_remnawave_user (это upsert: пользователя,
        которого панель уже знает, он обновит); есть — update_remnawave_user. Свежая подписка
        (награда за реферала, купон, покупка) id ещё не имеет, и update для неё падал с
        «RemnaWave id не найден»: человек оставался без пользователя в панели и без ссылки.
        """
        panel_id = subscription.remnawave_id
        if not settings.is_multi_tariff_enabled():
            user = await get_user_by_id(db, subscription.user_id)
            panel_id = getattr(user, 'remnawave_id', None)
        if panel_id:
            return await self.update_remnawave_user(
                db, subscription, reset_traffic=reset_traffic, reset_reason=reset_reason
            )
        return await self.create_remnawave_user(
            db, subscription, reset_traffic=reset_traffic, reset_reason=reset_reason
        )

    async def _defer_device_limit_reconciliation(
        self,
        db,
        subscription,
        user,
        *,
        action: Literal['create', 'update'],
        reset_traffic: bool,
        reset_reason: str | None,
    ) -> None:
        # Capture identity before rollback expires SQLAlchemy objects. The paid
        # purchase is already committed; retries only reconcile panel state.
        subscription_id, user_id = subscription.id, subscription.user_id
        from app.services.remnawave_retry_queue import remnawave_retry_queue

        if not remnawave_retry_queue.is_processing(subscription_id):
            remnawave_retry_queue.enqueue(
                subscription_id=subscription_id,
                user_id=user_id,
                action=action,
                reset_traffic=reset_traffic,
                reset_reason=reset_reason,
            )
        await db.rollback()
        await db.refresh(subscription)
        if user is not None:
            await db.refresh(user)

    async def _persisted_traffic_mode(self, db, subscription):
        mode = getattr(subscription, 'traffic_accounting_mode', None) or 'legacy'
        persisted = await db.scalar(
            select(Subscription.traffic_accounting_mode).where(Subscription.id == subscription.id)
        )
        return persisted if isinstance(persisted, str) else mode

    async def create_remnawave_user(
        self,
        db: AsyncSession,
        subscription: Subscription,
        *,
        reset_traffic: bool = False,
        reset_reason: str | None = None,
    ) -> RemnaWaveUser | None:
        from app.services.remnawave_retry_queue import mark_panel_sync_skipped

        mark_panel_sync_skipped(None)
        if await self._persisted_traffic_mode(db, subscription) != 'legacy':
            return await self._update_managed_remnawave_user(
                db, subscription, reset_traffic=reset_traffic, allow_suspended=True, reset_devices=None
            )
        try:
            user = await get_user_by_id(db, subscription.user_id)
            if not user:
                logger.error('Пользователь не найден', user_id=subscription.user_id)
                return None

            from app.services.grace_access_runtime import lock_grace_sensitive_panel_updates

            await lock_grace_sensitive_panel_updates(db, (subscription.id,))
            validation_success = await self.validate_and_clean_subscription(db, subscription, user)
            if not validation_success:
                logger.error('Ошибка валидации подписки для пользователя', _format_user_log=self._format_user_log(user))
                await db.rollback()
                return None

            open_grace_ids = await lock_grace_sensitive_panel_updates(db, (subscription.id,))
            await db.flush((subscription, user))
            await db.refresh(subscription)
            await db.refresh(user)
            preserve_open_grace = (
                subscription.id in open_grace_ids
                and user.status == 'active'
                and subscription.actual_status in (SubscriptionStatus.EXPIRED.value, SubscriptionStatus.LIMITED.value)
            )

            # Загружаем tariff заранее, чтобы избежать lazy loading в async контексте
            try:
                await db.refresh(subscription, ['tariff'])
            except Exception:
                pass  # tariff может быть None или уже загружен

            user_tag = self._resolve_user_tag(subscription)

            # Определяем внешний сквад из тарифа
            ext_squad_uuid = subscription.tariff.external_squad_uuid if subscription.tariff else None

            async with self.get_api_client() as api:
                hwid_limit = resolve_hwid_device_limit_for_payload(subscription)

                if preserve_open_grace:
                    remnawave_id = (
                        subscription.remnawave_id if settings.is_multi_tariff_enabled() else user.remnawave_id
                    )
                    if not remnawave_id:
                        logger.warning(
                            'Remnawave create/update deferred while grace is open and panel id is missing',
                            subscription_id=subscription.id,
                        )
                        await db.commit()
                        mark_panel_sync_skipped('grace_open_without_panel_id')
                        return None
                    # Открыт грейс: состояние подписки трогать нельзя, обновляем
                    # только карточку аккаунта.
                    updated_user = await patch_panel_account(
                        api,
                        user_id=remnawave_id,
                        description=settings.format_remnawave_user_description(
                            full_name=user.full_name,
                            username=user.username,
                            telegram_id=user.telegram_id,
                            email=user.email,
                            user_id=user.id,
                        ),
                        telegram_id=user.telegram_id,
                        email=user.email,
                        hwid_device_limit=hwid_limit,
                        tag=user_tag,
                    )
                    subscription.remnawave_short_uuid = updated_user.short_uuid
                    subscription.subscription_url = updated_user.subscription_url
                    subscription.subscription_crypto_link = updated_user.happ_crypto_link
                    await db.commit()
                    return updated_user

                # Multi-tariff mode: each subscription has its own Remnawave user
                if settings.is_multi_tariff_enabled():
                    updated_user = await self._create_or_update_remnawave_user_multi(
                        api,
                        user,
                        subscription,
                        db=db,
                        user_tag=user_tag,
                        hwid_limit=hwid_limit,
                        ext_squad_uuid=ext_squad_uuid,
                        reset_traffic=reset_traffic,
                        reset_reason=reset_reason,
                    )
                else:
                    updated_user = await self._create_or_update_remnawave_user_single(
                        api,
                        user,
                        subscription,
                        db=db,
                        user_tag=user_tag,
                        hwid_limit=hwid_limit,
                        ext_squad_uuid=ext_squad_uuid,
                        reset_traffic=reset_traffic,
                        reset_reason=reset_reason,
                    )

                subscription.remnawave_short_uuid = updated_user.short_uuid
                subscription.subscription_url = updated_user.subscription_url
                subscription.subscription_crypto_link = updated_user.happ_crypto_link
                if await self._panel_id_is_free_for(db, subscription, updated_user.id):
                    subscription.remnawave_id = updated_user.id
                else:
                    # `uq_subscriptions_remnawave_id` частично-уникален. В
                    # single-tariff соседняя подписка того же человека уже держит
                    # этот аккаунт — ровно то состояние, которое оставляет бэкфилл.
                    # Записать id второй строке значит словить IntegrityError уже
                    # ПОСЛЕ успешного PATCH в панель и откатить оплату вместе с ним.
                    # Адресация не теряется: остаётся `users.remnawave_id`.
                    logger.warning(
                        '⚠️ Панельный id уже закреплён за другой подпиской — адресуем через пользователя',
                        subscription_id=subscription.id,
                        remnawave_id=updated_user.id,
                    )
                # Одиночный режим адресует панель через человека — держим актуальным.
                # Мультитариф: аккаунты у подписок, но первый записываем и человеку,
                # иначе после возврата оператора в одиночный режим у него «нет аккаунта».
                if not settings.is_multi_tariff_enabled():
                    user.remnawave_id = updated_user.id
                elif not user.remnawave_id:
                    from app.services.panel_sync import user_panel_id_is_free_for

                    if await user_panel_id_is_free_for(db, user, updated_user.id):
                        user.remnawave_id = updated_user.id

                await db.commit()

                logger.info('✅ Создан/обновлен RemnaWave пользователь для подписки', subscription_id=subscription.id)
                logger.info('🔗 Ссылка на подписку', subscription_url=updated_user.subscription_url)
                strategy_name = settings.DEFAULT_TRAFFIC_RESET_STRATEGY
                logger.info('📊 Стратегия сброса трафика', strategy_name=strategy_name)
                return updated_user

        except asyncio.CancelledError:
            await db.rollback()
            raise
        except RemnaWaveAPIError as e:
            if isinstance(e, DeviceLimitReconciliationError):
                await self._defer_device_limit_reconciliation(
                    db, subscription, user, action='create', reset_traffic=reset_traffic, reset_reason=reset_reason
                )
                logger.error('HWID limit reconciliation deferred', error=e)
                return None
            await db.rollback()
            logger.error('Ошибка RemnaWave API', error=e)
            return None
        except Exception as e:
            await db.rollback()
            logger.error('Ошибка создания RemnaWave пользователя', error=e)
            return None

    async def _adopt_panel_user_by_short_uuid(self, api: RemnaWaveAPI, subscription) -> RemnaWaveUser | None:
        """Опознать уже существующего панельного пользователя подписки по shortUuid.

        Нужно ровно для строк, привязанных до апгрейда на 3.0.0: `uuid` из API
        исчез, числовой id ещё не проставлен бэкфилом, но `shortUuid` панель
        по-прежнему знает (`GET /api/users/by-short-uuid/{shortUuid}` сохранился).

        Возвращает None, если опознать нечем или не удалось — вызывающий тогда
        честно создаёт нового пользователя. Транзиентную ошибку пробрасываем:
        «панель моргнула» не должно превращаться в дубль аккаунта.
        """
        short_uuid = (getattr(subscription, 'remnawave_short_uuid', None) or '').strip()
        if not short_uuid:
            return None
        # Отсутствие аккаунта доказывает ТОЛЬКО 404 (его `get_user_by_short_uuid`
        # отдаёт как None). Любой другой ответ — 5xx на рестарте панели, 429,
        # таймаут — означает «не знаем», и проглотить его здесь нельзя: вызывающий
        # воспримет None как «создавать нового» и заведёт дубль рядом с живым
        # оплаченным аккаунтом. Пробрасываем — пусть операция честно упадёт.
        panel_user = await api.get_user_by_short_uuid(short_uuid)
        if panel_user is None:
            return None
        logger.info(
            '🔗 Панельный пользователь опознан по short_uuid — дубль не создаём',
            subscription_id=getattr(subscription, 'id', None),
            remnawave_id=panel_user.id,
        )
        return panel_user

    async def _panel_id_is_free_for(self, db: AsyncSession, subscription, panel_id: int | None) -> bool:
        return await panel_id_is_free_for(db, subscription, panel_id)

    async def _adopt_panel_id_for_update(self, db: AsyncSession, subscription, user, multi_tariff: bool) -> int | None:
        """Достать числовой id панели по shortUuid и сохранить его на строке.

        Нужно ровно для окна между миграцией 0104 и прогоном бэкфила, когда
        `remnawave_id` пуст у всех доапгрейдных строк. Возвращает None, если
        опознать нечем или панель этот shortUuid не знает — тогда вызывающий
        честно откажется от обновления.
        """
        short_uuid = (getattr(subscription, 'remnawave_short_uuid', None) or '').strip()
        if not short_uuid:
            return None
        try:
            async with self.get_api_client() as api:
                adopted = await api.get_user_by_short_uuid(short_uuid)
        except Exception as error:
            # Транзиент/деградация панели — не повод считать, что аккаунта нет.
            logger.warning(
                '⚠️ Не удалось опознать панельного пользователя по short_uuid для обновления',
                subscription_id=getattr(subscription, 'id', None),
                error=error,
            )
            return None
        if adopted is None:
            return None

        logger.info(
            '🔗 Панельный id восстановлен по short_uuid при обновлении',
            subscription_id=getattr(subscription, 'id', None),
            remnawave_id=adopted.id,
        )
        if multi_tariff:
            # Четвёртый писатель в частично-уникальную колонку. Но здесь мало
            # НЕ ЗАПИСАТЬ колонку: возвращённый id вызывающий тут же отправляет
            # в панель PATCH-ом. Если аккаунт держит соседняя подписка, такой
            # PATCH перепишет ЕЁ срок, лимиты и сквады — и это необратимо, в
            # отличие от отката транзакции. Поэтому отказываемся целиком.
            if not await self._panel_id_is_free_for(db, subscription, adopted.id):
                logger.warning(
                    '⚠️ Панельный id уже закреплён за другой подпиской — обновление отменено',
                    subscription_id=getattr(subscription, 'id', None),
                    remnawave_id=adopted.id,
                )
                return None
            subscription.remnawave_id = adopted.id
        else:
            # Только на User: в single-tariff все подписки одного пользователя
            # указывают на ОДИН панельный аккаунт, а `uq_subscriptions_remnawave_id`
            # частично-уникален — записав id второй строке, мы бы словили
            # IntegrityError и откатили вместе с ним уже применённое пополнение.
            user.remnawave_id = adopted.id
        await db.flush((subscription, user))
        return adopted.id

    async def _push_subscription_to_panel(
        self,
        api: RemnaWaveAPI,
        user: User,
        subscription: Subscription,
        *,
        db: AsyncSession | None = None,
        multi_tariff: bool,
        user_tag: str | None,
        hwid_limit: int | None,
        ext_squad_uuid: str | None,
        reset_traffic: bool,
        reset_reason: str | None,
    ) -> RemnaWaveUser:
        """Отправить подписку в панель через общий сервис синхронизации.

        Поиск аккаунта, сборка полей, создание/обновление и запись связи живут в
        ``app/services/panel_sync``: раньше это были две почти одинаковые копии
        здесь и ещё одиннадцать в других модулях.

        ``hwid_limit`` и ``ext_squad_uuid`` вызывающий считает заранее (он уже
        подгрузил тариф), поэтому здесь они перекрывают то, что сервис вывел бы
        сам, — вычисление одно и то же, но лишний обход тарифа не нужен.
        """
        payload = replace(
            build_panel_payload(user, subscription, multi_tariff=multi_tariff, user_tag=user_tag),
            hwid_device_limit=hwid_limit,
            external_squad_uuid=ext_squad_uuid,
        )
        result = await push_subscription(
            api,
            user,
            subscription,
            db=db,
            multi_tariff=multi_tariff,
            payload=payload,
        )
        if reset_traffic and result.action != 'queued':
            await self._reset_user_traffic(api, result.panel_user.id, user, reset_reason, db=db)
        return result.panel_user

    async def _create_or_update_remnawave_user_multi(
        self,
        api: RemnaWaveAPI,
        user: User,
        subscription: Subscription,
        *,
        db: AsyncSession | None = None,
        user_tag: str | None,
        hwid_limit: int | None,
        ext_squad_uuid: str | None,
        reset_traffic: bool,
        reset_reason: str | None,
    ) -> RemnaWaveUser:
        """Мультитариф: у каждой подписки свой пользователь панели."""
        return await self._push_subscription_to_panel(
            api,
            user,
            subscription,
            db=db,
            multi_tariff=True,
            user_tag=user_tag,
            hwid_limit=hwid_limit,
            ext_squad_uuid=ext_squad_uuid,
            reset_traffic=reset_traffic,
            reset_reason=reset_reason,
        )

    async def _create_or_update_remnawave_user_single(
        self,
        api: RemnaWaveAPI,
        user: User,
        subscription: Subscription,
        *,
        db: AsyncSession | None = None,
        user_tag: str | None,
        hwid_limit: int | None,
        ext_squad_uuid: str | None,
        reset_traffic: bool,
        reset_reason: str | None,
    ) -> RemnaWaveUser:
        """Одиночный режим тарифов: один пользователь панели на человека."""
        return await self._push_subscription_to_panel(
            api,
            user,
            subscription,
            db=db,
            multi_tariff=False,
            user_tag=user_tag,
            hwid_limit=hwid_limit,
            ext_squad_uuid=ext_squad_uuid,
            reset_traffic=reset_traffic,
            reset_reason=reset_reason,
        )

    async def _update_managed_remnawave_user(
        self, db, subscription, *, reset_traffic=False, allow_suspended=False, sync_squads=True, reset_devices=False
    ):
        from sqlalchemy.ext.asyncio import async_sessionmaker

        from app.database.models import TrafficAccountingState
        from app.services.traffic_accounting import AccountingConflict
        from app.services.traffic_accounting_delivery import deliver_account_projection
        from app.services.traffic_accounting_recreation import ensure_account_recreated
        from app.services.traffic_accounting_service import (
            AccountingAccountMissing,
            _fresh_panel,
            _require_lease,
            ensure_managed_account,
            lock_accounting_subscription,
            reconcile_account_locked,
        )

        try:
            _require_lease(db, subscription.id)
        except AccountingConflict:
            if db.dirty or db.new:
                raise AccountingConflict('Commit billing or acquire accounting lease before panel delivery') from None
            subscription, _ = await lock_accounting_subscription(db, subscription.id)
        subscription_id = subscription.id
        factory = async_sessionmaker(db.bind, expire_on_commit=False, autoflush=False)
        async with self.get_api_client() as api:
            phase = await db.scalar(
                select(TrafficAccountingState.phase).where(TrafficAccountingState.subscription_id == subscription_id)
            )
            if phase in {'prepared', 'recreating'}:
                await db.commit()
                if phase == 'prepared':
                    await ensure_managed_account(
                        factory, api, subscription_id, timezone=settings.REMNAWAVE_TRAFFIC_RESET_TIMEZONE
                    )
                else:
                    await ensure_account_recreated(factory, api, subscription_id)
                subscription, _ = await lock_accounting_subscription(db, subscription_id)
            try:
                panel = await _fresh_panel(db, api, subscription)
            except AccountingAccountMissing:
                # The public service already commits billing before delivery.
                # Keep its durable intent and release the caller's locks before
                # the independently checkpointed recreation transaction.
                await db.commit()
                await ensure_account_recreated(factory, api, subscription_id, allow_suspended=allow_suspended)
                subscription, _ = await lock_accounting_subscription(db, subscription_id)
                panel = await _fresh_panel(db, api, subscription)
            # reset_traffic is a legacy delivery hint, never a new entitlement.
            # Financial transactions persist their own base-grant intent; the
            # owned delivery coordinator consumes it exactly once.
            await reconcile_account_locked(db, subscription, panel)
            from app.services.traffic_accounting_sync import SYNC_FIELDS, stage_managed_sync

            fields = set(SYNC_FIELDS)
            if not sync_squads:
                fields.difference_update({'active_internal_squads', 'external_squad_uuid'})
            await stage_managed_sync(db, subscription, only_fields=fields)
            from app.services.panel_sync.writer import reset_managed_devices_once

            await reset_managed_devices_once(api, panel.id, enabled=reset_devices)
            # This public method already owns a commit in the legacy contract.
            # Commit the intent first; delivery never commits a financial caller.
            await db.commit()
            result = await deliver_account_projection(factory, api, subscription_id)
            await db.refresh(subscription)
            return result

    async def update_remnawave_user(
        self,
        db: AsyncSession,
        subscription: Subscription,
        *,
        reset_traffic: bool = False,
        reset_reason: str | None = None,
        sync_squads: bool = True,
    ) -> RemnaWaveUser | None:
        from app.services.remnawave_retry_queue import mark_panel_sync_skipped

        mark_panel_sync_skipped(None)
        if await self._persisted_traffic_mode(db, subscription) != 'legacy':
            return await self._update_managed_remnawave_user(
                db, subscription, reset_traffic=reset_traffic, sync_squads=sync_squads
            )
        try:
            user = await get_user_by_id(db, subscription.user_id)
            if not user:
                logger.error('Пользователь не найден', user_id=subscription.user_id)
                return None

            # Resolve the Remnawave panel id: prefer subscription-level in multi-tariff mode
            multi_tariff = settings.is_multi_tariff_enabled()
            remnawave_id = subscription.remnawave_id if multi_tariff else user.remnawave_id

            if not remnawave_id:
                # Строка была привязана к панели до апгрейда на 3.0.0: числового
                # id ей ещё не проставил бэкфил, но shortUuid панель знает.
                # Просто сдаться здесь нельзя — вызывающие этот метод (докупка
                # трафика и устройств, смена сквадов) результат не проверяют:
                # деньги списываются и коммитятся, а в панель не уезжает ничего.
                remnawave_id = await self._adopt_panel_id_for_update(db, subscription, user, multi_tariff)

            if not remnawave_id:
                logger.error(
                    'RemnaWave id не найден для пользователя',
                    user_id=subscription.user_id,
                    subscription_id=subscription.id,
                )
                return None

            # Routine outbound updates must not replace a temporary Telegram-only
            # overlay with the still-expired/limited billing state. A real renewal
            # changes actual_status to active and is intentionally allowed.
            from app.services.grace_access_runtime import (
                apply_recovered_grace_update_locked,
                lock_grace_sensitive_panel_updates,
            )

            open_grace_ids = await lock_grace_sensitive_panel_updates(db, (subscription.id,))
            await db.flush((subscription, user))
            # The caller may have loaded these objects before waiting for the
            # grace lock.  Re-read scalar billing/user state under that lock so
            # an older sync cannot overwrite a renewal that just completed.
            await db.refresh(subscription)
            await db.refresh(user)
            preserve_open_grace = (
                subscription.id in open_grace_ids
                and user.status == 'active'
                and subscription.actual_status in (SubscriptionStatus.EXPIRED.value, SubscriptionStatus.LIMITED.value)
            )
            if preserve_open_grace:
                logger.info(
                    'Routine Remnawave update masks grace-owned fields',
                    subscription_id=subscription.id,
                )
                async with self.get_api_client() as api:
                    # Открыт грейс: состояние подписки трогать нельзя, обновляем
                    # только карточку аккаунта.
                    updated_user = await patch_panel_account(
                        api,
                        user_id=remnawave_id,
                        description=settings.format_remnawave_user_description(
                            full_name=user.full_name,
                            username=user.username,
                            telegram_id=user.telegram_id,
                            email=user.email,
                            user_id=user.id,
                        ),
                        telegram_id=user.telegram_id,
                        email=user.email,
                        hwid_device_limit=resolve_hwid_device_limit_for_payload(subscription),
                        tag=self._resolve_user_tag(subscription),
                    )
                subscription.subscription_url = updated_user.subscription_url
                subscription.subscription_crypto_link = updated_user.happ_crypto_link
                await db.commit()
                return updated_user

            # Загружаем tariff заранее, чтобы избежать lazy loading в async контексте
            try:
                await db.refresh(subscription, ['tariff'])
            except Exception:
                pass  # tariff может быть None или уже загружен

            current_time = datetime.now(UTC)
            # Определяем актуальный статус для отправки в RemnaWave
            # НЕ меняем статус подписки здесь - это задача scheduled job
            is_actually_active = is_subscription_live(user, subscription, now=current_time)

            # Логируем если статус и end_date не согласованы (для отладки)
            if (
                subscription.status in (SubscriptionStatus.ACTIVE.value, SubscriptionStatus.TRIAL.value)
                and subscription.end_date <= current_time
            ):
                logger.warning(
                    '⚠️ update_remnawave_user: подписка имеет статус ACTIVE, но end_date <= now. Отправляем в RemnaWave как DISABLED, но НЕ меняем статус в БД.',
                    subscription_id=subscription.id,
                    end_date=subscription.end_date,
                    current_time=current_time,
                )

            user_tag = self._resolve_user_tag(subscription)

            # Определяем внешний сквад из тарифа
            ext_squad_uuid = subscription.tariff.external_squad_uuid if subscription.tariff else None

            async with self.get_api_client() as api:
                hwid_limit = resolve_hwid_device_limit_for_payload(subscription)

                # Сквады и внешний сквад уезжают только при явном sync_squads:
                # в рутинных обновлениях они уже назначены при создании подписки,
                # а пересылка устаревшего UUID даёт FK violation (A039).
                only_fields = {
                    'status',
                    'expire_at',
                    'traffic_limit_bytes',
                    'traffic_limit_strategy',
                    'telegram_id',
                    'email',
                    'description',
                    'tag',
                    'hwid_device_limit',
                }
                if sync_squads:
                    only_fields.update({'active_internal_squads', 'external_squad_uuid'})

                panel_payload = replace(
                    build_panel_payload(
                        user,
                        subscription,
                        multi_tariff=multi_tariff,
                        user_tag=user_tag,
                        now=current_time,
                    ),
                    hwid_device_limit=hwid_limit,
                    external_squad_uuid=ext_squad_uuid,
                )
                # Грейс принимает готовый набор полей: у него своя блокировка и
                # своя фазовая запись, но собирает запрос всё равно сервис.
                update_kwargs = panel_payload.update_kwargs(
                    user_id=remnawave_id, only_fields=only_fields, now=current_time
                )

                completed_grace = False
                updated_user = None
                if subscription.id in open_grace_ids:
                    completed_grace, updated_user = await apply_recovered_grace_update_locked(
                        db,
                        api,
                        subscription.id,
                        update_kwargs=update_kwargs,
                        source='subscription_service.update_remnawave_user',
                    )
                if not completed_grace:
                    # Аккаунт уже известен: адрес не перепроверяем, а «такого нет»
                    # разбирает ветка ниже — у неё своя проверка, стоит ли
                    # воскрешать подписку.
                    updated_user = (
                        await push_subscription(
                            api,
                            user,
                            subscription,
                            db=db,
                            multi_tariff=multi_tariff,
                            payload=panel_payload,
                            only_fields=only_fields,
                            identity=await self._known_panel_identity(api, user, subscription, remnawave_id),
                            create_if_missing=False,
                            recreate_on_missing=False,
                            reset_devices=False,
                            now=current_time,
                        )
                    ).panel_user
                if updated_user is None:
                    raise RemnaWaveAPIError('Remnawave returned no user after subscription renewal update')

                if reset_traffic:
                    if settings.is_multi_tariff_enabled():
                        reset_id = subscription.remnawave_id
                        if not reset_id:
                            logger.warning(
                                'Multi-tariff: subscription has no remnawave_id, skipping traffic reset',
                                subscription_id=subscription.id,
                                user_id=subscription.user_id,
                            )
                    else:
                        reset_id = user.remnawave_id
                    if reset_id:
                        await self._reset_user_traffic(
                            api,
                            reset_id,
                            user,
                            reset_reason,
                            db=db,
                        )

                subscription.subscription_url = updated_user.subscription_url
                subscription.subscription_crypto_link = updated_user.happ_crypto_link
                await link_subscription_panel_identity(db, subscription, remnawave_id)
                await db.commit()

                status_text = 'активным' if is_actually_active else 'истёкшим'
                logger.info(
                    '✅ Обновлен RemnaWave пользователь со статусом',
                    remnawave_id=remnawave_id,
                    status_text=status_text,
                )
                strategy_name = settings.DEFAULT_TRAFFIC_RESET_STRATEGY
                logger.info('📊 Стратегия сброса трафика', strategy_name=strategy_name)
                return updated_user

        except asyncio.CancelledError:
            # ``CancelledError`` is not an Exception on supported Python
            # versions.  Timeouts must still release advisory/SQLite locks.
            await db.rollback()
            raise
        except RemnaWaveAPIError as e:
            if isinstance(e, DeviceLimitReconciliationError):
                await self._defer_device_limit_reconciliation(
                    db, subscription, user, action='update', reset_traffic=reset_traffic, reset_reason=reset_reason
                )
                logger.error('HWID limit reconciliation deferred', error=e)
                return None
            # Rollback ДО пересоздания: advisory-локи grace должны быть отпущены
            # прежде, чем recreate re-входит в create_remnawave_user со своим локом.
            await db.rollback()
            if is_user_not_found_error(e):
                # Пользователя удалили из панели, пока подписка жива в боте, —
                # пересоздаём вместо ошибки (create-флоу сам найдёт/создаст
                # панель-юзера и сохранит новый id и ссылки в подписку).
                return await self.recreate_deleted_panel_user(
                    db, subscription, user=user, reset_traffic=reset_traffic, reset_reason=reset_reason
                )
            logger.error('Ошибка RemnaWave API', error=e)
            return None
        except Exception as e:
            await db.rollback()
            logger.error('Ошибка обновления RemnaWave пользователя', error=e)
            return None

    async def recreate_deleted_panel_user(
        self,
        db: AsyncSession,
        subscription: Subscription,
        *,
        user: User | None = None,
        reset_traffic: bool = False,
        reset_reason: str | None = None,
    ) -> RemnaWaveUser | None:
        """Пересоздаёт панель-юзера, удалённого из RemnaWave при живой подписке.

        Только для действующих подписок: пересоздавать DISABLED-юзера ради
        истёкшей подписки не нужно — админ удалил его намеренно.
        """
        # Сюда приходят после rollback: он экспирирует ORM-объекты, и первое же
        # чтение поля упало бы с MissingGreenlet — пересоздание не начиналось вовсе.
        await db.refresh(subscription)
        if user is not None:
            await db.refresh(user)

        is_actually_active = is_subscription_live(user, subscription)
        if not is_actually_active:
            logger.info(
                'Панель-юзер удалён из RemnaWave, подписка неактивна — пересоздание не требуется',
                subscription_id=subscription.id,
                user_id=subscription.user_id,
            )
            from app.services.remnawave_retry_queue import mark_panel_sync_skipped

            mark_panel_sync_skipped('deleted_panel_user_not_live')
            return None

        logger.warning(
            '⚠️ Панель-юзер удалён из RemnaWave при активной подписке — пересоздаём',
            subscription_id=subscription.id,
            user_id=subscription.user_id,
        )
        # Мультитариф: панель только что сказала, что аккаунта с этим id нет. Оставить
        # его человеку — значит отдать мёртвый адрес следующей покупке
        # (should_create_panel_account привязывает «свободный аккаунт человека»).
        # В одиночном режиме users.remnawave_id перезапишет сам create-флоу.
        dead_panel_id = subscription.remnawave_id
        if settings.is_multi_tariff_enabled() and dead_panel_id:
            subscription.remnawave_id = None
            if user is not None and user.remnawave_id == dead_panel_id:
                user.remnawave_id = None
        return await self.create_remnawave_user(
            db, subscription, reset_traffic=reset_traffic, reset_reason=reset_reason
        )

    @staticmethod
    def _format_user_log(user) -> str:
        """Форматирует идентификатор пользователя для логов."""
        if user.telegram_id:
            return f'user {user.telegram_id}'
        if user.email:
            return f'user {user.id} ({user.email})'
        return f'user {user.id}'

    async def _reset_user_traffic(
        self,
        api: RemnaWaveAPI,
        panel_user_id: int,
        user,  # User object вместо telegram_id
        reset_reason: str | None = None,
        *,
        db: AsyncSession | None = None,
    ) -> None:
        if not panel_user_id:
            return
        if db is not None:
            from app.database.models import TrafficAccountingState
            from app.services.traffic_accounting import AccountingConflict

            if isinstance(getattr(user, 'id', None), int):
                await db.execute(select(User.id).where(User.id == user.id).with_for_update())
            managed_id = await db.scalar(
                select(TrafficAccountingState.subscription_id)
                .where(TrafficAccountingState.panel_identity.like(f'{int(panel_user_id)}@%'))
                .limit(1)
            )
            if isinstance(managed_id, int):
                raise AccountingConflict('Managed accounting forbids a physical reset')

        try:
            await api.reset_user_traffic(panel_user_id)
            reason_text = f' ({reset_reason})' if reset_reason else ''
            logger.info(
                '🔄 Сброшен трафик RemnaWave', _format_user_log=self._format_user_log(user), reason_text=reason_text
            )
        except Exception as exc:
            logger.warning(
                '⚠️ Не удалось сбросить трафик RemnaWave', _format_user_log=self._format_user_log(user), error=exc
            )

    async def _known_panel_identity(self, api, user, subscription, panel_user_id: int) -> PanelIdentity:
        """Read a non-live account's date so its closing date goes in the first PATCH."""
        if not is_subscription_live(user, subscription):
            try:
                return PanelIdentity(panel_user=await api.get_user_by_id(panel_user_id), known_id=panel_user_id)
            except Exception as error:
                logger.warning(
                    'Не удалось прочитать дату панели перед гашением', panel_user_id=panel_user_id, error=error
                )
        return PanelIdentity(known_id=panel_user_id)

    async def extinguish_remnawave_expiry(
        self, db: AsyncSession, user: User, subscription: Subscription, panel_user_id: int | None
    ) -> bool:
        """Write an admin reset's status and expiry without creating a panel account."""
        if not panel_user_id:
            return False
        try:
            from app.services.grace_access_runtime import update_panel_user_grace_safe

            async with self.get_api_client() as api:
                result = await push_subscription(
                    api,
                    user,
                    subscription,
                    db=db,
                    multi_tariff=settings.is_multi_tariff_enabled(),
                    identity=await self._known_panel_identity(api, user, subscription, panel_user_id),
                    only_fields={'status', 'expire_at'},
                    create_if_missing=False,
                    recreate_on_missing=False,
                    reset_devices=False,
                    update_call=lambda **kwargs: update_panel_user_grace_safe(api, subscription.id, **kwargs),
                )
                return result.panel_user is not None and panel_date_is_closing(result.panel_user.expire_at)
        except Exception as error:
            logger.warning(
                'Не удалось погасить срок панели после обнуления', subscription_id=subscription.id, error=error
            )
            return False

    async def disable_remnawave_user(self, panel_user_id: int, db: AsyncSession | None = None) -> bool:
        """``db`` — сессия вызывающего, уже держащего grace-локи (пути удаления
        после ensure_no_open_grace_*): без её проброса grace-обёртка открыла бы
        вторую сессию и самодедлочилась об advisory-локи первой."""
        try:
            from app.services.grace_access_runtime import set_panel_user_enabled_state_grace_safe

            async with self.get_api_client() as api:
                await set_panel_user_enabled_state_grace_safe(
                    api,
                    panel_user_id,
                    enabled=False,
                    db=db,
                )
                logger.info('✅ Отключен RemnaWave пользователь', panel_user_id=panel_user_id)
                return True

        except Exception as e:
            error_msg = str(e).lower()
            # "User already disabled" - считаем успехом
            if 'already disabled' in error_msg:
                logger.info('✅ RemnaWave пользователь уже отключен', panel_user_id=panel_user_id)
                return True
            logger.error('Ошибка отключения RemnaWave пользователя', error=e)
            return False

    async def delete_remnawave_user(self, panel_user_id: int, db: AsyncSession | None = None) -> bool:
        """Полное удаление пользователя из панели RemnaWave (хуки прекращаются)."""
        try:
            async with self.get_api_client() as api:
                from sqlalchemy.ext.asyncio import async_sessionmaker

                from app.database.database import AsyncSessionLocal
                from app.services.traffic_accounting_lifecycle import checkpoint_managed_deletion

                factory = (
                    async_sessionmaker(db.bind, expire_on_commit=False, autoflush=False)
                    if db is not None
                    else AsyncSessionLocal
                )
                await checkpoint_managed_deletion(factory, api, panel_user_id)
                await api.delete_user(panel_user_id)
                logger.info('🗑 Удалён RemnaWave пользователь', panel_user_id=panel_user_id)
                return True

        except Exception as e:
            error_msg = str(e).lower()
            if 'not found' in error_msg or 'not exist' in error_msg:
                logger.info('🗑 RemnaWave пользователь уже удалён', panel_user_id=panel_user_id)
                return True
            logger.error('Ошибка удаления RemnaWave пользователя', error=e, panel_user_id=panel_user_id)
            return False

    async def enable_remnawave_user(self, panel_user_id: int, db: AsyncSession | None = None) -> bool:
        """Включить пользователя в RemnaWave (реактивация).

        ``db`` — сессия вызывающего, уже держащего grace-локи этих подписок
        (см. disable_remnawave_user)."""
        try:
            from app.services.grace_access_runtime import set_panel_user_enabled_state_grace_safe

            async with self.get_api_client() as api:
                from app.database.database import AsyncSessionLocal
                from app.services.traffic_accounting_lifecycle import try_enable_managed_account

                if db is not None:
                    handled, confirmed = await try_enable_managed_account(db, api, panel_user_id)
                else:
                    async with AsyncSessionLocal() as guard_db, guard_db.begin():
                        handled, confirmed = await try_enable_managed_account(guard_db, api, panel_user_id)
                if handled:
                    return confirmed
                await set_panel_user_enabled_state_grace_safe(
                    api,
                    panel_user_id,
                    enabled=True,
                    db=db,
                )
                logger.info('✅ Включен RemnaWave пользователь', panel_user_id=panel_user_id)
                return True

        except Exception as e:
            error_msg = str(e).lower()
            # "User already enabled" - считаем успехом
            if 'already enabled' in error_msg:
                logger.info('✅ RemnaWave пользователь уже включен', panel_user_id=panel_user_id)
                return True
            logger.error('Ошибка включения RemnaWave пользователя', error=e)
            return False

    async def get_remnawave_squads(self) -> list[dict] | None:
        """Получить список internal squads из RemnaWave."""
        try:
            async with self.get_api_client() as api:
                squads = await api.get_internal_squads()
                # Преобразуем в формат для sync_with_remnawave
                result = []
                for squad in squads:
                    result.append(
                        {
                            'uuid': squad.uuid,
                            'name': squad.name,
                        }
                    )
                logger.info('✅ Получено серверов из RemnaWave', result_count=len(result))
                return result

        except Exception as e:
            logger.error('Ошибка получения серверов из RemnaWave', error=e)
            return None

    async def revoke_subscription(
        self, db: AsyncSession, subscription: Subscription
    ) -> SubscriptionReissueResult | None:
        try:
            user = await get_user_by_id(db, subscription.user_id)
            if not user:
                return None
            if settings.is_multi_tariff_enabled():
                revoke_id = subscription.remnawave_id
                if not revoke_id:
                    logger.warning(
                        'Multi-tariff: subscription has no remnawave_id, cannot revoke',
                        subscription_id=subscription.id,
                        user_id=subscription.user_id,
                    )
                    return None
            else:
                revoke_id = user.remnawave_id
            if not revoke_id:
                return None

            async with self.get_api_client() as api:
                updated_user = await api.revoke_user_subscription(revoke_id)
                if not updated_user.subscription_url:
                    logger.error('Panel reissue response has no subscription URL', subscription_id=subscription.id)
                    return None

                subscription.remnawave_short_uuid = updated_user.short_uuid
                subscription.subscription_url = updated_user.subscription_url
                subscription.subscription_crypto_link = updated_user.happ_crypto_link
                await db.commit()

                # Revoking credentials does not remove HWID registrations. The
                # new link is already durable even if device deletion fails.
                try:
                    devices_reset = await api.reset_user_devices(revoke_id)
                except Exception as reset_error:
                    logger.warning('Reissued link but failed to reset devices', error=str(reset_error))
                    devices_reset = False

                logger.info('✅ Обновлена ссылка подписки', _format_user_log=self._format_user_log(user))
                return SubscriptionReissueResult(updated_user.subscription_url, bool(devices_reset))

        except Exception as e:
            logger.error('Ошибка обновления ссылки подписки', error=e)
            return None

    async def get_subscription_info(self, short_uuid: str) -> dict | None:
        try:
            async with self.get_api_client() as api:
                info = await api.get_subscription_info(short_uuid)
                return info

        except Exception as e:
            logger.error('Ошибка получения информации о подписке', error=e)
            return None

    async def sync_subscription_usage(self, db: AsyncSession, subscription: Subscription) -> bool:
        try:
            if await self._persisted_traffic_mode(db, subscription) in {'managed', 'migrating'}:
                from app.services.traffic_accounting_service import refresh_managed_account

                account = await refresh_managed_account(db, subscription)
                subscription.traffic_used_gb = max(
                    0.0, (subscription.traffic_limit_gb or 0) - account.remaining_bytes(datetime.now(UTC)) / 1024**3
                )
                await db.commit()
                return True
            user = await get_user_by_id(db, subscription.user_id)
            if not user:
                return False
            if settings.is_multi_tariff_enabled():
                sync_id = subscription.remnawave_id
                if not sync_id:
                    logger.warning(
                        'Multi-tariff: subscription has no remnawave_id, cannot sync usage',
                        subscription_id=subscription.id,
                        user_id=subscription.user_id,
                    )
                    return False
            else:
                sync_id = user.remnawave_id
            if not sync_id:
                return False

            async with self.get_api_client() as api:
                remnawave_user = await api.get_user_by_id(sync_id)
                if not remnawave_user:
                    return False

                used_gb = self._bytes_to_gb(remnawave_user.used_traffic_bytes)
                subscription.traffic_used_gb = used_gb

                await db.commit()

                logger.debug('Синхронизирован трафик для подписки ГБ', subscription_id=subscription.id, used_gb=used_gb)
                return True

        except Exception as e:
            logger.error('Ошибка синхронизации трафика', error=e)
            return False

    async def ensure_subscription_synced(
        self,
        db: AsyncSession,
        subscription: Subscription,
    ) -> tuple[bool, str | None]:
        """
        Проверяет и синхронизирует подписку с RemnaWave при необходимости.

        Если subscription_url отсутствует или данные не синхронизированы,
        пытается обновить/создать пользователя в RemnaWave.

        Returns:
            Tuple[bool, Optional[str]]: (успех, сообщение об ошибке)
        """
        try:
            user = await get_user_by_id(db, subscription.user_id)
            if not user:
                logger.error('Пользователь не найден для подписки', subscription_id=subscription.id)
                return False, 'user_not_found'

            # Проверяем, нужна ли синхронизация
            panel_user_id = subscription.remnawave_id if settings.is_multi_tariff_enabled() else user.remnawave_id
            needs_sync = not subscription.subscription_url or not panel_user_id

            if not needs_sync:
                # Проверяем, существует ли пользователь в RemnaWave
                try:
                    async with self.get_api_client() as api:
                        remnawave_user = await api.get_user_by_id(panel_user_id)
                        if not remnawave_user:
                            needs_sync = True
                            logger.warning(
                                'Пользователь не найден в RemnaWave, требуется синхронизация',
                                remnawave_id=panel_user_id,
                            )
                except Exception as check_error:
                    logger.warning('Не удалось проверить пользователя в RemnaWave', check_error=check_error)
                    # Продолжаем, возможно проблема временная

            if not needs_sync:
                return True, None

            logger.info(
                'Синхронизация подписки с RemnaWave',
                subscription_id=subscription.id,
                subscription_url=bool(subscription.subscription_url),
                remnawave_id=bool(panel_user_id),
            )

            # Пытаемся синхронизировать
            result = None
            if panel_user_id:
                # Пробуем обновить существующего пользователя
                result = await self.update_remnawave_user(
                    db,
                    subscription,
                    reset_traffic=False,
                )
                # Если update не удался (пользователь удалён из RemnaWave) — пробуем создать
                if not result:
                    logger.warning(
                        'Не удалось обновить пользователя в RemnaWave, пробуем создать заново',
                        remnawave_id=panel_user_id,
                    )
                    # Сбрасываем старый id, create_remnawave_user установит новый.
                    # Исторический uuid обнуляем ВМЕСТЕ с ним (до 3.0.0 так и было):
                    # иначе строка останется с uuid удалённого аккаунта при живом
                    # новом id, а бэкфилл строит по этой паре карту uuid -> id и
                    # выдаст grace-сессии мёртвого аккаунта живой, оплаченный.
                    if settings.is_multi_tariff_enabled():
                        subscription.remnawave_id = None
                        subscription.remnawave_uuid = None
                    else:
                        user.remnawave_id = None
                        user.remnawave_uuid = None
                    result = await self.create_remnawave_user(
                        db,
                        subscription,
                        reset_traffic=False,
                    )
            else:
                # Создаём нового пользователя
                result = await self.create_remnawave_user(
                    db,
                    subscription,
                    reset_traffic=False,
                )

            if result:
                await db.refresh(subscription)
                await db.refresh(user)
                logger.info(
                    'Подписка успешно синхронизирована с RemnaWave. URL',
                    subscription_id=subscription.id,
                    subscription_url=subscription.subscription_url,
                )
                return True, None
            logger.error('Не удалось синхронизировать подписку с RemnaWave', subscription_id=subscription.id)
            return False, 'sync_failed'

        except RemnaWaveAPIError as api_error:
            logger.error(
                'Ошибка RemnaWave API при синхронизации подписки', subscription_id=subscription.id, api_error=api_error
            )
            return False, 'api_error'
        except Exception as e:
            logger.error('Ошибка синхронизации подписки', subscription_id=subscription.id, error=e)
            return False, 'unknown_error'

    async def validate_and_clean_subscription(self, db: AsyncSession, subscription: Subscription, user: User) -> bool:
        try:
            needs_cleanup = False
            # Отдельно от `needs_cleanup`: «панель не знает этот id» и «аккаунт
            # принадлежит другому человеку» — разные вещи. Перепривязка по
            # shortUuid допустима только для первого; для второго она означала бы
            # «оставить чужой аккаунт», ровно то, ради чего проверка и стоит.
            panel_lost_the_id = False
            foreign_short_uuid = False
            user_log = self._format_user_log(user)

            # In multi-tariff mode, validate per-subscription panel id, not user-level id.
            # В single-tariff берём id пользователя, но при пустом — id самой
            # подписки: бэкфилл штатно оставляет строку пользователя
            # неразрешённой, заполнив при этом подписку, и без этого фолбэка
            # проверка считала бы аккаунт отсутствующим и стирала идентичность,
            # которую только что восстановили, — с пересозданием дубля в панели.
            if settings.is_multi_tariff_enabled():
                check_id = subscription.remnawave_id
            else:
                check_id = user.remnawave_id or subscription.remnawave_id

            if check_id:
                try:
                    async with self.get_api_client() as api:
                        remnawave_user = await api.get_user_by_id(check_id)

                        if not remnawave_user:
                            logger.warning(
                                '⚠️ id не найден в панели',
                                user_log=user_log,
                                remnawave_id=check_id,
                            )
                            needs_cleanup = True
                            panel_lost_the_id = True
                        elif (
                            user.telegram_id
                            and remnawave_user.telegram_id
                            and remnawave_user.telegram_id != user.telegram_id
                        ):
                            logger.warning(
                                '⚠️ Несоответствие telegram_id для panel',
                                user_log=user_log,
                                telegram_id=remnawave_user.telegram_id,
                            )
                            needs_cleanup = True
                except Exception as api_error:
                    logger.error('❌ Ошибка проверки пользователя в панели', api_error=api_error)
                    # A timeout/5xx is not proof that the panel user vanished.
                    # Preserve the panel id and abort so a retry cannot create a
                    # duplicate Remnawave account.
                    return False

            # Гейт по `panel_lost_the_id`, а НЕ по «не было check_id»: строка с
            # протухшим числовым id (панель его не знает) иначе теряла последний
            # шанс — очистка стирала единственный точный ключ восстановления.
            # И НЕ по `needs_cleanup`: тот же флаг ставит несовпадение владельца,
            # а для него перепривязка недопустима.
            if subscription.remnawave_short_uuid and (panel_lost_the_id or not check_id):
                # Раньше это однозначно значило «мусорные данные». После апгрейда
                # на 3.0.0 у той же комбинации есть второе прочтение: строка была
                # привязана к панели, а числовой id ей ещё не проставил бэкфил.
                # Разница принципиальна — очистка стирает remnawave_short_uuid,
                # единственный точный ключ восстановления связи. Поэтому решает
                # не догадка, а сама панель.
                try:
                    async with self.get_api_client() as api:
                        panel_user = await api.get_user_by_short_uuid(subscription.remnawave_short_uuid)
                except Exception as api_error:
                    logger.error(
                        '❌ Не удалось проверить short_uuid в панели — очистку не делаем',
                        subscription_id=subscription.id,
                        api_error=api_error,
                    )
                    return False

                panel_telegram_id = getattr(panel_user, 'telegram_id', None) if panel_user is not None else None
                if (
                    panel_user is not None
                    and user.telegram_id
                    and panel_telegram_id
                    and panel_telegram_id != user.telegram_id
                ):
                    # Нашли по shortUuid, но аккаунт чужой — привязывать нельзя.
                    logger.warning(
                        '⚠️ Аккаунт по short_uuid принадлежит другому telegram_id — не привязываем',
                        subscription_id=subscription.id,
                        panel_telegram_id=panel_telegram_id,
                    )
                    panel_user = None
                    needs_cleanup = True
                    foreign_short_uuid = True

                if panel_user is not None:
                    logger.info(
                        '🔗 Панельный пользователь опознан по short_uuid, проставляем remnawave_id',
                        subscription_id=subscription.id,
                        remnawave_id=panel_user.id,
                    )
                    # Та же защита частично-уникального индекса, что и в
                    # `create_remnawave_user`: соседняя подписка того же человека
                    # штатно держит этот аккаунт после бэкфила, и безусловная
                    # запись падала бы здесь на IntegrityError.
                    if await self._panel_id_is_free_for(db, subscription, panel_user.id):
                        subscription.remnawave_id = panel_user.id
                    else:
                        logger.warning(
                            '⚠️ Панельный id уже закреплён за другой подпиской — адресуем через пользователя',
                            subscription_id=subscription.id,
                            remnawave_id=panel_user.id,
                        )
                    if not settings.is_multi_tariff_enabled() and not user.remnawave_id:
                        user.remnawave_id = panel_user.id
                    await db.flush((subscription, user))
                    return True

                if foreign_short_uuid:
                    logger.warning('⚠️ short_uuid ведёт на аккаунт другого пользователя — связь рвём')
                else:
                    logger.warning('⚠️ У подписки есть short_uuid, но панель его не знает')
                needs_cleanup = True

            if needs_cleanup:
                logger.info('🧹 Очищаем мусорные данные подписки', user_log=user_log)

                subscription.remnawave_short_uuid = None
                subscription.remnawave_id = None
                # Вместе с id обнуляем и исторический uuid — иначе строка несёт
                # uuid удалённого аккаунта, а следующий id будет уже от нового:
                # бэкфилл строит по этой паре карту и свяжет grace-сессию
                # мёртвого аккаунта с живым. До 3.0.0 uuid чистился здесь же.
                subscription.remnawave_uuid = None
                subscription.subscription_url = ''
                subscription.subscription_crypto_link = ''

                if not settings.is_multi_tariff_enabled():
                    user.remnawave_id = None
                    user.remnawave_uuid = None

                # Keep cleanup in the caller's transaction.  Committing here
                # could burn a coupon/payment if the following panel create
                # fails; create_remnawave_user commits only after API success.
                await db.flush((subscription, user))
                logger.info('✅ Мусорные данные подготовлены к очистке', user_log=user_log)

            return True

        except Exception as e:
            logger.error('❌ Ошибка валидации подписки', _format_user_log=self._format_user_log(user), error=e)
            await db.rollback()
            return False

    async def get_countries_price_by_uuids(
        self,
        country_uuids: list[str],
        db: AsyncSession,
        *,
        promo_group_id: int | None = None,
    ) -> tuple[int, list[int]]:
        try:
            from app.database.crud.server_squad import get_server_squad_by_uuid

            total_price = 0
            prices_list = []

            for country_uuid in country_uuids:
                server = await get_server_squad_by_uuid(db, country_uuid)
                is_allowed = True
                if promo_group_id is not None and server:
                    allowed_ids = {pg.id for pg in server.allowed_promo_groups}
                    is_allowed = promo_group_id in allowed_ids

                if server and server.is_available and not server.is_full and is_allowed:
                    price = server.price_kopeks
                    total_price += price
                    prices_list.append(price)
                    logger.debug('🏷️ Страна ₽', display_name=server.display_name, price=price / 100)
                else:
                    default_price = 0
                    total_price += default_price
                    prices_list.append(default_price)
                    logger.warning(
                        '⚠️ Сервер недоступен, используем базовую цену: ₽',
                        country_uuid=country_uuid,
                        default_price=default_price / 100,
                    )

            logger.info('💰 Общая стоимость стран: ₽', total_price=total_price / 100)
            return total_price, prices_list

        except Exception as e:
            logger.error('Ошибка получения цен стран', error=e)
            default_prices = [0] * len(country_uuids)
            return sum(default_prices), default_prices

    def _gb_to_bytes(self, gb: int | None) -> int:
        if not gb:  # None or 0
            return 0
        return gb * 1024 * 1024 * 1024

    def _bytes_to_gb(self, bytes_value: int) -> float:
        if bytes_value == 0:
            return 0.0
        return bytes_value / (1024 * 1024 * 1024)

    async def propagate_tariff_squads(
        self, db: AsyncSession, tariff_id: int, new_squads: list[str], *, concurrency: int = 5
    ) -> PropagateSquadsResult:
        """Применяет изменение серверов тарифа к активным подпискам и синхронизирует с RemnaWave.

        Если new_squads пустой — означает "все серверы", будут подставлены все доступные.
        Синхронизация с RemnaWave выполняется параллельно с ограничением concurrency.
        Паттерн: предзагрузка данных → параллельные API-вызовы → один commit.
        """
        squads_to_set = list(new_squads)
        if not squads_to_set:
            all_servers, _ = await get_all_server_squads(db, available_only=True, limit=10000)
            squads_to_set = [s.squad_uuid for s in all_servers if s.squad_uuid]

        result = await db.execute(
            select(Subscription).where(
                Subscription.tariff_id == tariff_id,
                Subscription.status.in_([SubscriptionStatus.ACTIVE.value, SubscriptionStatus.TRIAL.value]),
            )
        )
        subscriptions = result.scalars().all()

        if not subscriptions:
            return PropagateSquadsResult(total=0, synced=0)

        for sub in subscriptions:
            sub.connected_squads = squads_to_set
        await db.commit()

        # Предзагружаем пользователей и тарифы — никаких DB-операций внутри gather
        user_ids = [sub.user_id for sub in subscriptions]
        users_result = await db.execute(select(User).where(User.id.in_(user_ids)))
        users_map = {u.id: u for u in users_result.scalars().all()}

        for sub in subscriptions:
            try:
                await db.refresh(sub, ['tariff'])
            except Exception as exc:
                logger.warning('Не удалось предзагрузить тариф подписки', subscription_id=sub.id, error=exc)

        # Параллельная синхронизация: один API-клиент, только HTTP-вызовы внутри gather
        failed_ids: list[int] = []
        synced = 0

        from app.services.grace_access_runtime import update_panel_user_grace_safe

        async with self.get_api_client() as api:
            semaphore = asyncio.Semaphore(concurrency)

            async def _sync_one(sub: Subscription) -> bool:
                async with semaphore:
                    try:
                        user = users_map.get(sub.user_id)
                        if not user:
                            return False
                        if settings.is_multi_tariff_enabled():
                            remnawave_id = sub.remnawave_id
                            if not remnawave_id:
                                logger.warning(
                                    'Multi-tariff: subscription has no remnawave_id, skipping squad sync',
                                    subscription_id=sub.id,
                                    user_id=sub.user_id,
                                )
                                return False
                        else:
                            remnawave_id = user.remnawave_id
                        if not remnawave_id:
                            return False

                        ext_squad_uuid = sub.tariff.external_squad_uuid if sub.tariff else None

                        update_kwargs = dict(
                            user_id=remnawave_id,
                            description=settings.format_remnawave_user_description(
                                full_name=user.full_name,
                                username=user.username,
                                telegram_id=user.telegram_id,
                                email=user.email,
                                user_id=user.id,
                            ),
                        )

                        # Пустой список не шлём: [] снял бы у панель-юзера ВСЕ
                        # сквады (у подписки без connected_squads это не намерение
                        # «отключить», а просто отсутствие данных) — как в dev.
                        if sub.connected_squads:
                            update_kwargs['active_internal_squads'] = sub.connected_squads

                        # Не отправляем null — RemnaWave API не принимает null для externalSquadUuid (A039)
                        if ext_squad_uuid is not None:
                            update_kwargs['external_squad_uuid'] = ext_squad_uuid

                        updated_user = await update_panel_user_grace_safe(
                            api,
                            sub.id,
                            **update_kwargs,
                        )

                        # Сохраняем в памяти — commit будет после gather
                        sub.subscription_url = updated_user.subscription_url
                        sub.subscription_crypto_link = updated_user.happ_crypto_link
                        return True

                    except Exception as e:
                        logger.warning(
                            'Не удалось обновить сквады в RemnaWave',
                            subscription_id=sub.id,
                            user_id=sub.user_id,
                            error=e,
                        )
                        return False

            results = await asyncio.gather(*[_sync_one(sub) for sub in subscriptions])

        for i, success in enumerate(results):
            if success:
                synced += 1
            else:
                failed_ids.append(subscriptions[i].id)

        # Один commit после всех API-вызовов
        try:
            await db.commit()
        except Exception as commit_error:
            logger.error('Ошибка фиксации транзакции при синхронизации скводов', error=commit_error)
            await db.rollback()
            failed_ids = [sub.id for sub in subscriptions]
            synced = 0

        propagate_result = PropagateSquadsResult(total=len(subscriptions), synced=synced, failed_ids=failed_ids)

        if failed_ids:
            logger.warning(
                'Частичная синхронизация скводов с RemnaWave',
                tariff_id=tariff_id,
                total=propagate_result.total,
                synced=synced,
                failed_ids=failed_ids,
            )
        else:
            logger.info(
                'Обновлены сквады подписок для тарифа',
                tariff_id=tariff_id,
                total=propagate_result.total,
                synced=synced,
            )

        return propagate_result


async def reset_subscription_with_panel(db, user: User, subscription: Subscription) -> dict:
    """Обнулить подписку «как будто не оформляли» и снять доступ в панели RemnaWave,
    НЕ удаляя пользователя из БД (тикеты и аккаунт остаются).

    Панельного пользователя ОТКЛЮЧАЕМ (disable), а не удаляем — обратимо. Дальше юзер
    может купить тариф с нуля. Возвращает ``{'panel_disabled': bool, 'panel_user_id': int|None}``.
    """
    from app.database.crud.subscription import reset_subscription
    from app.services.cashera_recurring_cancel import cancel_cashera_recurring_for_subscription_safe
    from app.services.payment.lava import cancel_lava_recurring_for_subscription_safe

    # Подписка обнуляется «как будто не оформляли» — СБП-автопродление Platega
    # обязано умереть вместе с ней, иначе следующий push-коллбек продлит и
    # заново включит только что обнулённую подписку (и банк продолжит списывать).
    from app.services.payment.platega import cancel_platega_recurring_for_subscription_safe

    await cancel_platega_recurring_for_subscription_safe(db, subscription.id)

    await cancel_lava_recurring_for_subscription_safe(db, subscription.id)
    await cancel_cashera_recurring_for_subscription_safe(db, subscription.id)
    # В мультитарифном режиме у каждой подписки свой панельный id — НЕ откатываемся
    # на user.remnawave_id (это легаси single-tariff id, иначе можно отключить
    # не того панельного пользователя). В single-tariff fallback на user корректен.
    if settings.is_multi_tariff_enabled():
        panel_user_id = getattr(subscription, 'remnawave_id', None)
    else:
        panel_user_id = getattr(subscription, 'remnawave_id', None) or getattr(user, 'remnawave_id', None)

    panel_disabled = False
    if panel_user_id:
        try:
            panel_disabled = await SubscriptionService().disable_remnawave_user(panel_user_id)
        except Exception as e:
            logger.warning('Не удалось отключить пользователя в RemnaWave при обнулении подписки', error=e)
    else:
        logger.warning(
            'Обнуление подписки: панельный id не найден, отключение в панели пропущено',
            subscription_id=getattr(subscription, 'id', None),
        )

    await reset_subscription(db, subscription)
    expiry_extinguished = await SubscriptionService().extinguish_remnawave_expiry(db, user, subscription, panel_user_id)
    return {
        'panel_disabled': panel_disabled,
        'panel_user_id': panel_user_id,
        'panel_expiry_extinguished': expiry_extinguished,
    }
