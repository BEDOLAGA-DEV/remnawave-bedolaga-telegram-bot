import asyncio
import gzip
import html as html_lib
import json as json_lib
import math
import os
import shutil
import tarfile
import tempfile
from contextlib import ExitStack
from dataclasses import asdict, dataclass
from datetime import UTC, date as dt_date, datetime, time as dt_time, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import aiofiles
import pyzipper
import structlog
from aiogram.types import FSInputFile
from sqlalchemy import inspect, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import selectinload
from sqlalchemy.pool import NullPool

from app.config import settings
from app.database.database import AsyncSessionLocal, engine, sync_postgres_sequences
from app.database.models import (
    AccessPolicy,
    AdminAuditLog,
    AdminRole,
    AdminTestPayment,
    AdvertisingCampaign,
    AdvertisingCampaignRegistration,
    AnorePayment,
    AntilopayPayment,
    AppleIAPAbuseEvent,
    AppleIAPAccount,
    AppleNotification,
    AppleTransaction,
    AuraPayPayment,
    BroadcastHistory,
    ButtonClickLog,
    CabinetRefreshToken,
    CasheraPayment,
    CisPayPayment,
    CloudPaymentsPayment,
    ContestAttempt,
    ContestRound,
    ContestTemplate,
    CryptoBotPayment,
    DiscountOffer,
    DonutPayment,
    EmailTemplate,
    EtoplatezhiPayment,
    FaqPage,
    FaqSetting,
    FreekassaPayment,
    GuestPurchase,
    HeleketPayment,
    InfoPage,
    JupiterPayment,
    KassaAiPayment,
    LandingPage,
    LavaPayment,
    MainMenuButton,
    MenuLayoutHistory,
    MonitoringLog,
    MulenPayPayment,
    NewsArticle,
    NewsCategory,
    NewsTag,
    OverpayPayment,
    Pal24Payment,
    ParityPayPayment,
    PartnerApplication,
    PayHotPayment,
    PaymentMethodConfig,
    PinnedMessage,
    PlategaPayment,
    Poll,
    PollAnswer,
    PollOption,
    PollQuestion,
    PollResponse,
    PrivacyPolicy,
    PromoCode,
    PromoCodeUse,
    PromoGroup,
    PromoOfferLog,
    PromoOfferTemplate,
    PublicOffer,
    Raffle,
    RaffleAnnulRequest,
    RaffleDrawEntry,
    RaffleDrawEvent,
    RaffleNotificationLog,
    RaffleNotificationRule,
    RaffleParticipantProfile,
    RaffleParticipation,
    RafflePaymentAward,
    RafflePdConsentPage,
    RafflePiiKey,
    RafflePrize,
    RaffleThreshold,
    RaffleTicket,
    RaffleWinner,
    RecurrentPayments,
    ReferralContest,
    ReferralContestEvent,
    ReferralContestVirtualParticipant,
    ReferralEarning,
    ReferralRewardLevel,
    RequiredChannel,
    RioPayPayment,
    RollyPayPayment,
    SavedPaymentMethod,
    SentNotification,
    ServerSquad,
    ServiceRule,
    SeverPayPayment,
    Squad,
    Subscription,
    SubscriptionConversion,
    SubscriptionEvent,
    SubscriptionServer,
    SubscriptionTemporaryAccess,
    SupportAuditLog,
    SystemSetting,
    TabPayPayment,
    Tariff,
    Ticket,
    TicketMessage,
    TicketNotification,
    TrafficPurchase,
    Transaction,
    User,
    UserChannelSubscription,
    UserMessage,
    UserPromoGroup,
    UserRole,
    WataPayment,
    WebApiToken,
    Webhook,
    WebhookDelivery,
    WelcomeText,
    WheelConfig,
    WheelPrize,
    WheelSpin,
    WithdrawalRequest,
    YandexClientIdMap,
    YooKassaPayment,
    payment_method_promo_groups,
    server_squad_promo_groups,
    tariff_promo_groups,
)
from app.services.backup_restore_safety import resolve_archive_member, validate_psql_script
from app.services.backup_s3_config import DeliveryResult, S3Target, load_s3_targets
from app.services.backup_s3_service import upload_to_s3
from app.utils.backup_io import run_file_operation
from app.utils.timezone import format_local_datetime


logger = structlog.get_logger(__name__)

# Таблицы, строки которых нельзя писать в журнал при ошибке восстановления.
_REDACTED_RESTORE_TABLES = frozenset({'raffle_pii_keys', 'raffle_participant_profiles'})


async def _terminate_competing_backends(conn) -> int:
    """Drop other DB sessions so a restore TRUNCATE can grab its ACCESS EXCLUSIVE lock.

    TRUNCATE needs ACCESS EXCLUSIVE, which conflicts with the ACCESS SHARE the live
    bot/cabinet hold on every table they read (same deployment, same DB). Without this the
    TRUNCATE waits out lock_timeout and fails with LockNotAvailableError, then the per-table
    fallback hits the same wall (Telegram bug #649289). A restore is destructive by
    definition — it wipes and replaces the data — so terminating the other sessions is
    acceptable; they reconnect onto the restored data. Best-effort: if the DB role lacks
    privilege to signal backends, we log and leave the previous behaviour unchanged.

    Returns the number of backends terminated (0 on failure).
    """
    try:
        result = await conn.execute(
            text(
                'SELECT pg_terminate_backend(pid) FROM pg_stat_activity '
                'WHERE datname = current_database() AND pid <> pg_backend_pid()'
            )
        )
        terminated = len(result.fetchall())
        if terminated:
            logger.info('🔌 Завершены конкурирующие сессии БД перед TRUNCATE', terminated=terminated)
        return terminated
    except Exception as e:
        logger.warning('Не удалось завершить конкурирующие сессии БД перед TRUNCATE (best-effort)', error=e)
        return 0


@dataclass
class BackupMetadata:
    timestamp: str
    version: str = '1.2'
    database_type: str = 'postgresql'
    backup_type: str = 'full'
    tables_count: int = 0
    total_records: int = 0
    compressed: bool = True
    file_size_bytes: int = 0
    created_by: int | None = None


@dataclass
class BackupSettings:
    auto_backup_enabled: bool = True
    backup_interval_hours: int = 24
    backup_time: str = '03:00'
    max_backups_keep: int = 7
    compression_enabled: bool = True
    include_logs: bool = False
    backup_location: str = '/app/data/backups'


class BackupService:
    def __init__(self, bot=None):
        self.bot = bot
        self.backup_dir = Path(settings.BACKUP_LOCATION).expanduser().resolve()
        self.backup_dir.mkdir(parents=True, exist_ok=True)
        self.data_dir = self.backup_dir.parent
        self.archive_format_version = '2.0'
        self._auto_backup_task = None
        # Сериализует start/stop scheduler-таски. На холодном старте
        # start_auto_backup зовут конкурентно до 6 раз (по одному на каждую
        # BACKUP_* настройку из _apply_to_settings + вызов из main.py): без
        # лока два вызова одновременно проходят cancel-await старой таски,
        # оба создают новые циклы, второй перезаписывает _auto_backup_task —
        # первый цикл осиротевает и живёт параллельно. Осиротевшие циклы
        # одновременно пишут один gzip-архив и рвут его (#3030).
        self._scheduler_lock = asyncio.Lock()
        self._backup_lock = asyncio.Lock()
        self._settings = self._load_settings()

        self._base_backup_models = [
            SystemSetting,
            ServiceRule,
            Squad,
            ServerSquad,
            PromoGroup,
            Tariff,  # Tariff должен быть ДО Subscription из-за FK
            User,
            PromoCode,
            WelcomeText,
            UserMessage,
            Subscription,
            SubscriptionServer,
            SubscriptionConversion,
            Transaction,
            YooKassaPayment,
            CryptoBotPayment,
            MulenPayPayment,
            Pal24Payment,
            PromoCodeUse,
            # Правила уровней — конфигурация, а не история, и без них восстановленный
            # бот встаёт с включённой схемой 'levels' (она лежит в SystemSetting и
            # переживает восстановление) и пустой таблицей правил: цепочка не находит
            # ни одного уровня и молча не платит НИЧЕГО, без ошибки в логах.
            # Идёт после Tariff: ссылается на него через referrer/referee_tariff_id.
            ReferralRewardLevel,
            ReferralEarning,
            SentNotification,
            DiscountOffer,
            BroadcastHistory,
            AdvertisingCampaign,
            AdvertisingCampaignRegistration,
            Ticket,
            TicketMessage,
            SupportAuditLog,
            WebApiToken,
            # --- Payment providers (FK: users, transactions) ---
            HeleketPayment,
            WataPayment,
            PlategaPayment,
            CloudPaymentsPayment,
            FreekassaPayment,
            KassaAiPayment,
            RioPayPayment,
            SeverPayPayment,
            RollyPayPayment,
            OverpayPayment,
            AuraPayPayment,
            AntilopayPayment,
            EtoplatezhiPayment,
            JupiterPayment,
            DonutPayment,
            LavaPayment,
            CisPayPayment,
            CasheraPayment,
            PayHotPayment,
            AnorePayment,
            TabPayPayment,
            ParityPayPayment,
            AppleIAPAccount,
            AppleTransaction,
            AppleNotification,
            AppleIAPAbuseEvent,
            SavedPaymentMethod,
            # --- Settings/content ---
            PaymentMethodConfig,
            PrivacyPolicy,
            PublicOffer,
            RecurrentPayments,
            FaqSetting,
            FaqPage,
            PinnedMessage,
            MainMenuButton,
            MenuLayoutHistory,
            EmailTemplate,
            InfoPage,
            # --- News (FK: none / self-contained) ---
            NewsCategory,
            NewsTag,
            NewsArticle,
            # --- Landing / Guest purchases (FK: users, tariffs, landings) ---
            LandingPage,
            GuestPurchase,
            # --- Yandex analytics (FK: users) ---
            YandexClientIdMap,
            # --- User data (FK: users, promo_groups, subscriptions) ---
            UserPromoGroup,
            TrafficPurchase,
            SubscriptionEvent,
            SubscriptionTemporaryAccess,
            PromoOfferTemplate,
            PromoOfferLog,
            # --- Referral/contests (FK: users) ---
            WithdrawalRequest,
            ReferralContest,
            ReferralContestEvent,
            ReferralContestVirtualParticipant,
            ContestTemplate,
            ContestRound,
            ContestAttempt,
            # --- Polls (FK chain: polls -> questions -> options -> answers) ---
            Poll,
            PollQuestion,
            PollOption,
            PollResponse,
            PollAnswer,
            # --- Webhooks ---
            Webhook,
            WebhookDelivery,
            # --- Wheel (FK chain: configs -> prizes -> spins) ---
            WheelConfig,
            WheelPrize,
            WheelSpin,
            # --- Raffles (FK order: raffles -> thresholds/prizes -> awards -> tickets -> events -> entries/winners) ---
            Raffle,
            RaffleThreshold,
            RafflePrize,
            RafflePaymentAward,
            RaffleTicket,
            RaffleDrawEvent,
            RaffleDrawEntry,
            RaffleWinner,
            RaffleParticipantProfile,
            RaffleParticipation,
            RaffleNotificationRule,
            RaffleNotificationLog,
            RaffleAnnulRequest,
            RafflePdConsentPage,
            # Ключи анкет нужны, чтобы восстановленные анкеты читались: бэкап с ними
            # расшифровывает ПДн — храните бэкапы как секрет или задайте ключ в окружении.
            RafflePiiKey,
            AdminTestPayment,
            # --- Support ---
            TicketNotification,
            ButtonClickLog,
            # --- RBAC / Admin ---
            AdminRole,
            UserRole,
            AccessPolicy,
            AdminAuditLog,
            # --- Channels / Partners ---
            RequiredChannel,
            UserChannelSubscription,
            PartnerApplication,
            CabinetRefreshToken,
        ]

        self.backup_models_ordered = self._base_backup_models.copy()

        if self._settings.include_logs:
            self.backup_models_ordered.append(MonitoringLog)

        self.association_tables = {
            'server_squad_promo_groups': server_squad_promo_groups,
            'tariff_promo_groups': tariff_promo_groups,
            'payment_method_promo_groups': payment_method_promo_groups,
        }

    def _load_settings(self) -> BackupSettings:
        """Загружает настройки бекапов из `settings` (а не напрямую из env).

        `SystemSettingsService.set_value` (вызывается при сохранении из кабинета)
        делает `setattr(settings, key, value)`, поэтому чтение через `settings.*`
        автоматически подхватывает изменения из БД. Чтение через `os.getenv`
        работало бы только до первого изменения через UI.
        """
        return BackupSettings(
            auto_backup_enabled=bool(settings.BACKUP_AUTO_ENABLED),
            backup_interval_hours=int(settings.BACKUP_INTERVAL_HOURS or 24),
            backup_time=str(settings.BACKUP_TIME or '03:00'),
            max_backups_keep=int(settings.BACKUP_MAX_KEEP or 7),
            compression_enabled=bool(settings.BACKUP_COMPRESSION),
            include_logs=bool(settings.BACKUP_INCLUDE_LOGS),
            backup_location=str(settings.BACKUP_LOCATION or '/app/data/backups'),
        )

    def reload_settings_from_db(self) -> BackupSettings:
        """Перечитывает настройки из `settings` (которые синхронизируются с БД).

        Используется в `_auto_backup_loop` перед расчётом next_run, чтобы изменения
        BACKUP_TIME/BACKUP_INTERVAL_HOURS из кабинета вступали в силу без рестарта
        бота. Также может быть вызван из SystemSettingsService для немедленного
        применения изменений (перезапуск scheduler-таски).

        Обновляет вычисляемые поля, которые зависят от настроек:
        - `backup_dir` — берётся из `BACKUP_LOCATION`
        - `backup_models_ordered` — включает MonitoringLog только при `include_logs`
        """
        new_settings = self._load_settings()
        old_location = self._settings.backup_location
        old_include_logs = self._settings.include_logs
        self._settings = new_settings

        # BACKUP_LOCATION мог измениться — обновляем backup_dir / data_dir
        if new_settings.backup_location != old_location:
            self.backup_dir = Path(new_settings.backup_location).expanduser().resolve()
            self.backup_dir.mkdir(parents=True, exist_ok=True)
            self.data_dir = self.backup_dir.parent

        # BACKUP_INCLUDE_LOGS мог измениться — пересобираем список моделей
        if new_settings.include_logs != old_include_logs:
            self.backup_models_ordered = self._base_backup_models.copy()
            if new_settings.include_logs:
                self.backup_models_ordered.append(MonitoringLog)

        return self._settings

    def _parse_backup_time(self) -> tuple[int, int]:
        time_str = (self._settings.backup_time or '').strip()

        try:
            parts = time_str.split(':')
            if len(parts) != 2:
                raise ValueError('Invalid time format')

            hours, minutes = map(int, parts)

            if not (0 <= hours < 24 and 0 <= minutes < 60):
                raise ValueError('Hours or minutes out of range')

            return hours, minutes

        except ValueError:
            default_hours, default_minutes = 3, 0
            logger.warning(
                "Некорректное значение BACKUP_TIME=''. Используется значение по умолчанию 03:00.",
                backup_time=self._settings.backup_time,
            )
            self._settings.backup_time = '03:00'
            return default_hours, default_minutes

    def _get_timezone(self) -> ZoneInfo:
        tz_name = settings.TIMEZONE or 'UTC'
        try:
            return ZoneInfo(tz_name)
        except Exception:
            logger.warning('Некорректная TIMEZONE, для расчёта бекапов используется UTC', timezone=tz_name)
            return ZoneInfo('UTC')

    def _format_local(self, dt: datetime) -> str:
        """UTC-aware datetime → строка в settings.TIMEZONE с меткой зоны для логов.

        Все лог-строки о времени запуска идут через этот хелпер, чтобы оператор
        везде видел время, совпадающее с его BACKUP_TIME, а не UTC (#3030).
        """
        return dt.astimezone(self._get_timezone()).strftime('%d.%m.%Y %H:%M:%S %Z')

    def _calculate_next_backup_datetime(self, reference: datetime | None = None) -> datetime:
        """Ближайший запуск по BACKUP_TIME, интерпретированному в settings.TIMEZONE.

        Раньше часы/минуты из настроек подставлялись напрямую в UTC-«сейчас»:
        TZ контейнера игнорировался, и бекап уезжал на разницу с UTC (для MSK —
        на 3 часа, #3030). settings.TIMEZONE наследует env TZ, так что
        BACKUP_TIME теперь означает локальное время оператора. Возвращается
        aware-datetime в UTC — сам цикл продолжает жить в UTC.
        """
        reference = reference or datetime.now(UTC)
        # Naive reference → трактуем как UTC (конвенция кодбазы). Иначе astimezone
        # ниже интерпретировал бы его в системной зоне хоста и сдвинул расчёт —
        # тот же класс бага, что #3030.
        if reference.tzinfo is None:
            reference = reference.replace(tzinfo=UTC)
        hours, minutes = self._parse_backup_time()

        tz = self._get_timezone()
        local_reference = reference.astimezone(tz)
        next_local = local_reference.replace(hour=hours, minute=minutes, second=0, microsecond=0)
        if next_local <= local_reference:
            next_local += timedelta(days=1)

        return next_local.astimezone(UTC)

    def _get_backup_interval(self) -> timedelta:
        hours = self._settings.backup_interval_hours

        if hours <= 0:
            logger.warning(
                'Некорректное значение BACKUP_INTERVAL_HOURS. Используется значение по умолчанию 24.', hours=hours
            )
            hours = 24
            self._settings.backup_interval_hours = hours

        return timedelta(hours=hours)

    @staticmethod
    def _next_future_run(next_run: datetime, interval: timedelta, now: datetime) -> datetime:
        """Advance next_run by one interval, skipping any already-missed slots.

        A stale schedule (downtime, a first run computed in the past, or an interval
        shorter than how long a backup takes) otherwise made _auto_backup_loop fire a
        backup for EACH missed slot back-to-back — the reported "кидает 6 файлов подряд"
        (Telegram bug #650541). Advancing straight to the next FUTURE slot caps it at one
        catch-up backup.
        """
        next_run = next_run + interval
        while next_run <= now:
            next_run += interval
        return next_run

    def _get_models_for_backup(self, include_logs: bool) -> list[Any]:
        models = self._base_backup_models.copy()

        if include_logs:
            if MonitoringLog not in models:
                models.append(MonitoringLog)
        else:
            models = [model for model in models if model is not MonitoringLog]

        return models

    def _resolve_command_path(self, command: str, env_var: str) -> str | None:
        override = os.getenv(env_var)
        if override:
            override_path = Path(override)
            if override_path.exists() and os.access(override_path, os.X_OK):
                return str(override_path)
            logger.warning('Путь из недоступен или не является исполняемым', override=override, env_var=env_var)

        resolved = shutil.which(command)
        if resolved:
            return resolved

        return None

    async def create_backup(
        self, created_by: int | None = None, compress: bool = True, include_logs: bool = None
    ) -> tuple[bool, str, str | None]:
        # Ротация следующего запуска не должна удалить TAR, пока он нужен для доставки.
        async with self._backup_lock:
            return await self._create_backup(created_by, compress, include_logs)

    async def _create_backup(
        self, created_by: int | None, compress: bool, include_logs: bool | None
    ) -> tuple[bool, str, str | None]:
        try:
            logger.info('📄 Начинаем создание бекапа...')

            if include_logs is None:
                include_logs = self._settings.include_logs

            overview = await self._collect_database_overview()

            timestamp = datetime.now(UTC)
            archive_suffix = '.tar.gz' if compress else '.tar'

            with tempfile.TemporaryDirectory() as temp_dir:
                temp_path = Path(temp_dir)
                staging_dir = temp_path / 'backup'
                await asyncio.to_thread(lambda: staging_dir.mkdir(parents=True, exist_ok=True))

                database_info = await self._dump_database(staging_dir, include_logs=include_logs)
                database_info.setdefault('tables_count', overview.get('tables_count', 0))
                database_info.setdefault('total_records', overview.get('total_records', 0))
                files_info = await self._collect_files(staging_dir, include_logs=include_logs)
                data_snapshot_info = await self._collect_data_snapshot(staging_dir)

                metadata = {
                    'format_version': self.archive_format_version,
                    'timestamp': datetime.now(UTC).isoformat(),
                    'database_type': 'postgresql' if settings.is_postgresql() else 'sqlite',
                    'backup_type': 'full',
                    'tables_count': overview.get('tables_count', 0),
                    'total_records': overview.get('total_records', 0),
                    'compressed': True,
                    'created_by': created_by,
                    'database': database_info,
                    'files': files_info,
                    'data_snapshot': data_snapshot_info,
                    'settings': asdict(self._settings),
                }

                metadata_path = staging_dir / 'metadata.json'
                async with aiofiles.open(metadata_path, 'w', encoding='utf-8') as meta_file:
                    await meta_file.write(json_lib.dumps(metadata, ensure_ascii=False, indent=2))

                def _write_archive() -> Path:
                    # Ручной и плановый запуски могут попасть в одну секунду.
                    # Резервируем имя при открытии, не перезаписывая уже создаваемый TAR.
                    moment = timestamp
                    while True:
                        path = self.backup_dir / f'backup_{moment:%Y%m%d_%H%M%S}{archive_suffix}'
                        try:
                            with tarfile.open(path, 'x:gz' if compress else 'x') as archive:
                                for item in staging_dir.iterdir():
                                    archive.add(item, arcname=item.name)
                        except FileExistsError:
                            moment += timedelta(seconds=1)
                        else:
                            return path

                backup_path = await run_file_operation(_write_archive)
                filename = backup_path.name

            file_size = (await asyncio.to_thread(backup_path.stat)).st_size

            await self._cleanup_old_backups()

            size_mb = file_size / 1024 / 1024
            message = (
                f'✅ Бекап успешно создан!\n'
                f'📁 Файл: {filename}\n'
                f'📊 Таблиц: {overview.get("tables_count", 0)}\n'
                f'📈 Записей: {overview.get("total_records", 0):,}\n'
                f'💾 Размер: {size_mb:.2f} MB'
            )

            logger.info(message)

        except Exception as e:
            error_msg = f'❌ Ошибка создания бекапа: {e!s}'
            logger.error(error_msg, exc_info=True)

            if self.bot:
                await self._send_backup_notification('error', error_msg)

            return False, error_msg, None

        # Внешняя доставка не меняет результат создания локальной копии.
        try:
            if self.bot and not settings.BACKUP_S3_ENABLED:
                await self._send_backup_notification('success', message, str(backup_path))
            await self._deliver_backup(backup_path, message)
        except Exception:
            logger.warning('Локальный бекап создан, не удалось завершить доставку')
        return True, message, str(backup_path)

    @staticmethod
    def _invalidate_restored_caches() -> None:
        """Сбросить кэши, читающие восстановленные таблицы.

        Восстановление пишет строки НАПРЯМУЮ, минуя crud, а сброс кэша уровней
        живёт именно в crud. Без этого бот продолжал бы начислять по правилам,
        которые только что заменили: экран показывает восстановленную лестницу,
        а платит доресторная — до перезапуска.
        """
        from app.services.raffle import pii
        from app.services.referral_reward_service import ReferralRewardLevelService

        ReferralRewardLevelService.invalidate_cache()
        # Ключи анкет розыгрышей пришли из бэкапа: связку перечитать из БД.
        pii.reset_cache()

    async def restore_backup(self, backup_file_path: str, clear_existing: bool = False) -> tuple[bool, str]:
        try:
            logger.info('📄 Начинаем восстановление из файла', backup_file_path=backup_file_path)

            backup_path = Path(backup_file_path)
            if not await asyncio.to_thread(backup_path.exists):
                return False, f'❌ Файл бекапа не найден: {backup_file_path}'

            # Ключи анкет, созданные после бэкапа, не должны пропасть ни при каком режиме
            # восстановления (полная замена схемы через psql тоже): после восстановления
            # они возвращаются в связку только для расшифровки.
            kept_keys = await self._snapshot_raffle_pii_keys()

            if self._is_archive_backup(backup_path):
                success, message = await self._restore_from_archive(backup_path, clear_existing)
            else:
                success, message = await self._restore_from_legacy(backup_path, clear_existing)

            await self._return_raffle_pii_keys(kept_keys)

            if success and self.bot:
                await self._send_backup_notification('restore_success', message)
            elif not success and self.bot:
                await self._send_backup_notification('restore_error', message)

            return success, message

        except Exception as e:
            error_msg = f'❌ Ошибка восстановления: {e!s}'
            logger.error(error_msg, exc_info=True)

            if self.bot:
                await self._send_backup_notification('restore_error', error_msg)

            return False, error_msg

    @staticmethod
    async def _snapshot_raffle_pii_keys() -> list[dict[str, Any]]:
        try:
            async with AsyncSessionLocal() as db:
                rows = (await db.execute(select(RafflePiiKey).order_by(RafflePiiKey.id))).scalars().all()
                return [{'encryption_key': row.encryption_key, 'search_key': row.search_key} for row in rows]
        except Exception as error:
            logger.warning('Ключи анкет розыгрышей не прочитаны перед восстановлением', error_type=type(error).__name__)
            return []

    @staticmethod
    async def _return_raffle_pii_keys(records: list[dict[str, Any]]) -> None:
        from app.services.raffle import pii

        try:
            if records:
                async with AsyncSessionLocal() as db:
                    await pii.merge_restored_keys(db, records)
                    await db.commit()
        except Exception as error:
            # Значения ключей не логируются.
            logger.error('Ключи анкет розыгрышей не возвращены после восстановления', error_type=type(error).__name__)
        finally:
            pii.reset_cache()

    async def _collect_database_overview(self) -> dict[str, Any]:
        overview: dict[str, Any] = {
            'tables_count': 0,
            'total_records': 0,
            'tables': [],
        }

        try:
            async with engine.begin() as conn:
                table_names = await conn.run_sync(lambda sync_conn: inspect(sync_conn).get_table_names())

                for table_name in table_names:
                    try:
                        result = await conn.execute(text(f'SELECT COUNT(*) FROM {table_name}'))
                        count = result.scalar_one()
                    except Exception:
                        count = 0

                    overview['tables'].append({'name': table_name, 'rows': count})
                    overview['total_records'] += count

                overview['tables_count'] = len(table_names)
        except Exception as exc:
            logger.warning('Не удалось собрать статистику по БД', exc=exc)

        return overview

    async def _dump_database(self, staging_dir: Path, include_logs: bool) -> dict[str, Any]:
        if settings.is_postgresql():
            pg_dump_path = self._resolve_command_path('pg_dump', 'PG_DUMP_PATH')

            if pg_dump_path:
                dump_path = staging_dir / 'database.sql'
                await self._dump_postgres(dump_path, pg_dump_path)
                size = (
                    (await asyncio.to_thread(dump_path.stat)).st_size
                    if await asyncio.to_thread(dump_path.exists)
                    else 0
                )
                return {
                    'type': 'postgresql',
                    'path': dump_path.name,
                    'size_bytes': size,
                    'format': 'sql',
                    'tool': pg_dump_path,
                }

            logger.info('pg_dump не найден в PATH. Используется ORM-дамп в формате JSON')
            json_info = await self._dump_postgres_json(staging_dir, include_logs)
            return json_info

        dump_path = staging_dir / 'database.sqlite'
        await self._dump_sqlite(dump_path)
        size = (await asyncio.to_thread(dump_path.stat)).st_size if await asyncio.to_thread(dump_path.exists) else 0
        return {
            'type': 'sqlite',
            'path': dump_path.name,
            'size_bytes': size,
            'format': 'file',
        }

    async def _dump_postgres(self, dump_path: Path, pg_dump_path: str):
        env = os.environ.copy()
        env.update(
            {
                'PGHOST': settings.POSTGRES_HOST,
                'PGPORT': str(settings.POSTGRES_PORT),
                'PGUSER': settings.POSTGRES_USER,
                'PGPASSWORD': settings.POSTGRES_PASSWORD,
            }
        )

        command = [
            pg_dump_path,
            '--format=plain',
            '--no-owner',
            '--no-privileges',
            settings.POSTGRES_DB,
        ]

        logger.info('📦 Экспорт PostgreSQL через pg_dump ...', pg_dump_path=pg_dump_path)
        await asyncio.to_thread(lambda: dump_path.parent.mkdir(parents=True, exist_ok=True))

        with open(dump_path, 'wb') as dump_file:
            process = await asyncio.create_subprocess_exec(
                *command,
                stdout=dump_file,
                stderr=asyncio.subprocess.PIPE,
                env=env,
            )
            _, stderr = await process.communicate()

        if process.returncode != 0:
            error_text = stderr.decode() if stderr else 'pg_dump error'
            raise RuntimeError(f'pg_dump завершился с ошибкой: {error_text}')

        logger.info('✅ PostgreSQL dump создан', dump_path=dump_path)

    async def _dump_postgres_json(self, staging_dir: Path, include_logs: bool) -> dict[str, Any]:
        models_to_backup = self._get_models_for_backup(include_logs)
        (
            backup_data,
            association_data,
            total_records,
            tables_count,
        ) = await self._export_database_via_orm(models_to_backup)

        dump_path = staging_dir / 'database.json'
        dump_structure = {
            'metadata': {
                'timestamp': datetime.now(UTC).isoformat(),
                'version': 'orm-1.0',
                'database_type': 'postgresql',
                'tables_count': tables_count,
                'total_records': total_records,
            },
            'data': backup_data,
            'associations': association_data,
        }

        async with aiofiles.open(dump_path, 'w', encoding='utf-8') as dump_file:
            await dump_file.write(json_lib.dumps(dump_structure, ensure_ascii=False, indent=2))

        size = (await asyncio.to_thread(dump_path.stat)).st_size if await asyncio.to_thread(dump_path.exists) else 0

        logger.info('✅ PostgreSQL экспортирован через ORM в JSON', dump_path=dump_path)

        return {
            'type': 'postgresql',
            'path': dump_path.name,
            'size_bytes': size,
            'format': 'json',
            'tool': 'orm',
            'format_version': 'orm-1.0',
            'tables_count': tables_count,
            'total_records': total_records,
        }

    async def _dump_sqlite(self, dump_path: Path):
        sqlite_path = Path(settings.SQLITE_PATH)
        if not await asyncio.to_thread(sqlite_path.exists):
            raise FileNotFoundError(f'SQLite база данных не найдена по пути {sqlite_path}')

        await asyncio.to_thread(lambda: dump_path.parent.mkdir(parents=True, exist_ok=True))
        await asyncio.to_thread(shutil.copy2, sqlite_path, dump_path)
        logger.info('✅ SQLite база данных скопирована', dump_path=dump_path)

    async def _export_database_via_orm(
        self,
        models_to_backup: list[Any],
    ) -> tuple[dict[str, list[dict[str, Any]]], dict[str, list[dict[str, Any]]], int, int]:
        backup_data: dict[str, list[dict[str, Any]]] = {}
        total_records = 0

        async with AsyncSessionLocal() as db:
            try:
                for model in models_to_backup:
                    table_name = model.__tablename__
                    logger.info('📊 Экспортируем таблицу', table_name=table_name)

                    try:
                        query = select(model)

                        if model == User:
                            query = query.options(selectinload(User.subscriptions).selectinload(Subscription.tariff))
                        elif model == Subscription:
                            query = query.options(selectinload(Subscription.user))
                        elif model == Transaction:
                            query = query.options(selectinload(Transaction.user))

                        result = await db.execute(query)
                        records = result.scalars().all()
                    except Exception as table_exc:
                        logger.warning(
                            '⚠️ Ошибка экспорта таблицы, пропускаем',
                            table_name=table_name,
                            error=str(table_exc),
                        )
                        await db.rollback()
                        backup_data[table_name] = []
                        continue

                    table_data: list[dict[str, Any]] = []
                    for record in records:
                        record_dict: dict[str, Any] = {}
                        for column in model.__table__.columns:
                            value = getattr(record, column.name)

                            if value is None:
                                record_dict[column.name] = None
                            elif isinstance(value, (datetime, dt_date, dt_time)):
                                record_dict[column.name] = value.isoformat()
                            elif isinstance(value, Decimal):
                                record_dict[column.name] = float(value)
                            elif isinstance(value, float) and (math.isnan(value) or math.isinf(value)):
                                record_dict[column.name] = 0.0
                            elif isinstance(value, (list, dict)):
                                try:
                                    record_dict[column.name] = json_lib.dumps(value) if value is not None else None
                                except TypeError:
                                    record_dict[column.name] = str(value)
                            elif hasattr(value, '__dict__'):
                                record_dict[column.name] = str(value)
                            else:
                                record_dict[column.name] = value

                        table_data.append(record_dict)

                    backup_data[table_name] = table_data
                    total_records += len(table_data)

                    logger.info(
                        '✅ Экспортировано записей из таблицы', table_data_count=len(table_data), table_name=table_name
                    )

                association_data = await self._export_association_tables(db)
                for records in association_data.values():
                    total_records += len(records)

                tables_count = len(models_to_backup) + len(association_data)
                return backup_data, association_data, total_records, tables_count

            except Exception as exc:
                logger.error('Ошибка при экспорте данных', exc=exc)
                raise

    @staticmethod
    def _resolve_log_file() -> Path | None:
        """LOG_FILE to include in the archive, or ``None``.

        A path written through the admin settings (a DB override) must stay inside the
        application directory and must not be a hidden file; otherwise the archive could
        carry any readable file of the server. A path from the environment is taken as is.
        """
        from app.services.settings_access_policy import confine_path
        from app.services.system_settings_service import bot_configuration_service

        if not settings.LOG_FILE:
            return None
        if bot_configuration_service.has_override('LOG_FILE'):
            confined = confine_path(settings.LOG_FILE)
            if confined is None:
                logger.warning('LOG_FILE из настроек вне каталога приложения, в бэкап не включён')
            return confined
        return Path(settings.LOG_FILE)

    async def _collect_files(self, staging_dir: Path, include_logs: bool) -> list[dict[str, Any]]:
        files_info: list[dict[str, Any]] = []
        files_dir = staging_dir / 'files'
        await asyncio.to_thread(lambda: files_dir.mkdir(parents=True, exist_ok=True))

        log_path = self._resolve_log_file() if include_logs else None
        if log_path is not None:
            if await asyncio.to_thread(log_path.is_file):
                dest = files_dir / log_path.name
                await asyncio.to_thread(shutil.copy2, log_path, dest)
                files_info.append(
                    {
                        'path': str(log_path),
                        'relative_path': f'files/{log_path.name}',
                    }
                )

        if not files_info and await asyncio.to_thread(files_dir.exists):
            await asyncio.to_thread(files_dir.rmdir)

        return files_info

    async def _collect_data_snapshot(self, staging_dir: Path) -> dict[str, Any]:
        data_dir = staging_dir / 'data'
        snapshot_info: dict[str, Any] = {
            'path': str(self.data_dir),
            'items': 0,
        }

        if not await asyncio.to_thread(self.data_dir.exists):
            return snapshot_info

        counter = {'items': 0}

        def _copy_data():
            data_dir.mkdir(parents=True, exist_ok=True)
            for item in self.data_dir.iterdir():
                if item.resolve() == self.backup_dir.resolve():
                    continue

                destination = data_dir / item.name
                if item.is_dir():
                    shutil.copytree(item, destination, dirs_exist_ok=True)
                else:
                    shutil.copy2(item, destination)
                counter['items'] += 1

        await asyncio.to_thread(_copy_data)
        snapshot_info['items'] = counter['items']
        return snapshot_info

    def _is_archive_backup(self, backup_path: Path) -> bool:
        suffixes = backup_path.suffixes
        if (len(suffixes) >= 2 and suffixes[-2:] == ['.tar', '.gz']) or (suffixes and suffixes[-1] == '.tar'):
            return True
        try:
            return tarfile.is_tarfile(backup_path)
        except Exception:
            return False

    async def _restore_from_archive(
        self,
        backup_path: Path,
        clear_existing: bool,
    ) -> tuple[bool, str]:
        with tempfile.TemporaryDirectory() as temp_dir:
            temp_path = Path(temp_dir)

            mode = 'r:gz' if backup_path.suffixes and backup_path.suffixes[-1] == '.gz' else 'r'

            def _extract_archive() -> None:
                # Decompress + extract off the event loop so a large restore doesn't freeze the bot.
                with tarfile.open(backup_path, mode) as tar:
                    tar.extractall(temp_path, filter='data')

            await asyncio.to_thread(_extract_archive)

            metadata_path = temp_path / 'metadata.json'
            if not await asyncio.to_thread(metadata_path.exists):
                return False, '❌ Метаданные бекапа отсутствуют'

            async with aiofiles.open(metadata_path, encoding='utf-8') as meta_file:
                metadata = json_lib.loads(await meta_file.read())

            logger.info('📊 Загружен бекап формата', metadata=metadata.get('format_version', 'unknown'))

            database_info = metadata.get('database', {})
            metadata.get('data_snapshot', {})
            files_info = metadata.get('files', [])

            if database_info.get('type') == 'postgresql':
                db_format = database_info.get('format', 'sql')
                default_name = 'database.json' if db_format == 'json' else 'database.sql'
                dump_file = resolve_archive_member(temp_path, database_info.get('path', default_name))

                if db_format == 'json':
                    await self._restore_postgres_json(dump_file, clear_existing)
                else:
                    await self._restore_postgres(dump_file, clear_existing)
            else:
                dump_file = resolve_archive_member(temp_path, database_info.get('path', 'database.sqlite'))
                await self._restore_sqlite(dump_file, clear_existing)

            data_dir = temp_path / 'data'
            if await asyncio.to_thread(data_dir.exists):
                await self._restore_data_snapshot(data_dir, clear_existing)

            if files_info:
                await self._restore_files(files_info, temp_path)

            self._invalidate_restored_caches()

            message = (
                f'✅ Восстановление завершено!\n'
                f'📊 Таблиц: {metadata.get("tables_count", 0)}\n'
                f'📈 Записей: {metadata.get("total_records", 0):,}\n'
                f'📅 Дата бекапа: {metadata.get("timestamp", "неизвестно")}'
            )

            logger.info(message)
            return True, message

    async def _restore_postgres(self, dump_path: Path, clear_existing: bool):
        if not await asyncio.to_thread(dump_path.exists):
            raise FileNotFoundError(f'Dump PostgreSQL не найден: {dump_path}')

        psql_path = self._resolve_command_path('psql', 'PSQL_PATH')
        if not psql_path:
            raise FileNotFoundError(
                'psql не найден в PATH. Установите клиент PostgreSQL или выполните восстановление из JSON дампа'
            )

        # До очистки схемы: дамп с мета-командами psql отвергается, пока база цела.
        await asyncio.to_thread(validate_psql_script, dump_path)

        # -X: без ~/.psqlrc; ON_ERROR_STOP: первая ошибка останавливает psql, а не
        # продолжает выполнять остаток файла (в том числе отвергнутый сервером COPY).
        psql_base = [psql_path, '-X', '-v', 'ON_ERROR_STOP=1']

        env = os.environ.copy()
        env.update(
            {
                'PGHOST': settings.POSTGRES_HOST,
                'PGPORT': str(settings.POSTGRES_PORT),
                'PGUSER': settings.POSTGRES_USER,
                'PGPASSWORD': settings.POSTGRES_PASSWORD,
            }
        )

        if clear_existing:
            logger.info('🗑️ Полная очистка схемы PostgreSQL перед восстановлением')
            drop_command = [
                *psql_base,
                settings.POSTGRES_DB,
                '-c',
                'DROP SCHEMA public CASCADE; CREATE SCHEMA public; GRANT ALL ON SCHEMA public TO public;',
            ]
            proc = await asyncio.create_subprocess_exec(
                *drop_command,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=env,
            )
            _, stderr = await proc.communicate()
            if proc.returncode != 0:
                raise RuntimeError(f'Не удалось очистить схему: {stderr.decode()}')

        logger.info('📥 Восстановление PostgreSQL через psql ...', psql_path=psql_path)
        restore_command = [
            *psql_base,
            settings.POSTGRES_DB,
            '-f',
            str(dump_path),
        ]
        proc = await asyncio.create_subprocess_exec(
            *restore_command,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
        )
        stdout, stderr = await proc.communicate()

        if proc.returncode != 0:
            raise RuntimeError(f'Ошибка psql: {stderr.decode()}')

        logger.info('✅ PostgreSQL восстановлен', dump_path=dump_path)

    async def _restore_postgres_json(self, dump_path: Path, clear_existing: bool):
        if not await asyncio.to_thread(dump_path.exists):
            raise FileNotFoundError(f'JSON дамп PostgreSQL не найден: {dump_path}')

        async with aiofiles.open(dump_path, encoding='utf-8') as dump_file:
            dump_data = json_lib.loads(await dump_file.read())

        metadata = dump_data.get('metadata', {})
        backup_data = dump_data.get('data', {})
        association_data = dump_data.get('associations', {})

        await self._restore_database_payload(
            backup_data,
            association_data,
            metadata,
            clear_existing,
        )

        logger.info('✅ PostgreSQL восстановлен из ORM JSON', dump_path=dump_path)

    async def _restore_sqlite(self, dump_path: Path, clear_existing: bool):
        if not await asyncio.to_thread(dump_path.exists):
            raise FileNotFoundError(f'SQLite файл не найден: {dump_path}')

        target_path = Path(settings.SQLITE_PATH)
        await asyncio.to_thread(lambda: target_path.parent.mkdir(parents=True, exist_ok=True))

        if clear_existing and await asyncio.to_thread(target_path.exists):
            await asyncio.to_thread(target_path.unlink)

        await asyncio.to_thread(shutil.copy2, dump_path, target_path)
        logger.info('✅ SQLite база восстановлена', target_path=target_path)

    async def _restore_data_snapshot(self, source_dir: Path, clear_existing: bool):
        if not await asyncio.to_thread(source_dir.exists):
            return

        def _restore():
            self.data_dir.mkdir(parents=True, exist_ok=True)
            for item in source_dir.iterdir():
                if item.name == self.backup_dir.name:
                    continue

                destination = self.data_dir / item.name
                if clear_existing and destination.exists():
                    if destination.is_dir():
                        shutil.rmtree(destination)
                    else:
                        destination.unlink()

                if item.is_dir():
                    shutil.copytree(item, destination, dirs_exist_ok=True)
                else:
                    shutil.copy2(item, destination)

        await asyncio.to_thread(_restore)
        logger.info('📁 Снимок директории data восстановлен')

    async def _restore_files(self, files_info: list[dict[str, Any]], temp_path: Path):
        allowed_base = await asyncio.to_thread(self.data_dir.resolve)

        for file_info in files_info:
            relative_path = file_info.get('relative_path')
            target_path = Path(file_info.get('path', ''))
            if not relative_path or not target_path:
                continue

            target_resolved = await asyncio.to_thread(target_path.resolve)
            if not str(target_resolved).startswith(str(allowed_base) + os.sep) and target_resolved != allowed_base:
                logger.warning('Заблокирована запись за пределами data_dir', target_path=target_path)
                continue

            source_file = await asyncio.to_thread((temp_path / relative_path).resolve)
            temp_path_resolved = await asyncio.to_thread(temp_path.resolve)
            if not str(source_file).startswith(str(temp_path_resolved) + os.sep):
                logger.warning('Path traversal в relative_path', relative_path=relative_path)
                continue

            if not await asyncio.to_thread(source_file.exists):
                logger.warning('Файл отсутствует в архиве', relative_path=relative_path)
                continue

            await asyncio.to_thread(lambda: target_resolved.parent.mkdir(parents=True, exist_ok=True))
            await asyncio.to_thread(shutil.copy2, source_file, target_resolved)
            logger.info('📁 Файл восстановлен', target_resolved=target_resolved)

    async def _restore_database_payload(
        self,
        backup_data: dict[str, list[dict[str, Any]]],
        association_data: dict[str, list[dict[str, Any]]],
        metadata: dict[str, Any],
        clear_existing: bool,
    ) -> tuple[int, int]:
        if not backup_data:
            raise ValueError('❌ Файл бекапа не содержит данных')

        logger.info('📊 Загружен дамп', metadata=metadata.get('timestamp', 'неизвестная дата'))

        estimated_records = metadata.get('total_records')
        if estimated_records is None:
            estimated_records = sum(len(records) for records in backup_data.values())
            estimated_records += sum(len(records) for records in association_data.values())

        logger.info('📈 Содержит записей', estimated_records=estimated_records)

        restored_records = 0
        restored_tables = 0

        async with AsyncSessionLocal() as db:
            try:
                if clear_existing:
                    logger.warning('🗑️ Очищаем существующие данные...')
                    await self._clear_database_tables(db, backup_data)

                models_for_restore = self._get_models_for_backup(True)
                models_by_table = {model.__tablename__: model for model in models_for_restore}

                pre_restore_tables = {'promo_groups', 'tariffs'}
                for table_name in pre_restore_tables:
                    model = models_by_table.get(table_name)
                    if not model:
                        continue

                    records = backup_data.get(table_name, [])
                    if not records:
                        continue

                    logger.info(
                        '🔥 Восстанавливаем таблицу (записей)', table_name=table_name, records_count=len(records)
                    )
                    restored = await self._restore_table_records(
                        db,
                        model,
                        table_name,
                        records,
                        clear_existing,
                    )
                    restored_records += restored

                    if restored:
                        restored_tables += 1
                        logger.info('✅ Таблица восстановлена', table_name=table_name)

                await self._restore_users_without_referrals(
                    db,
                    backup_data,
                    models_by_table,
                )

                for model in models_for_restore:
                    table_name = model.__tablename__

                    if table_name == 'users' or table_name in pre_restore_tables:
                        continue

                    records = backup_data.get(table_name, [])
                    if not records:
                        continue

                    logger.info(
                        '🔥 Восстанавливаем таблицу (записей)', table_name=table_name, records_count=len(records)
                    )
                    restored = await self._restore_table_records(
                        db,
                        model,
                        table_name,
                        records,
                        clear_existing,
                    )
                    restored_records += restored

                    if restored:
                        restored_tables += 1
                        logger.info('✅ Таблица восстановлена', table_name=table_name)

                # Flush все изменения перед обновлением реферальных связей
                await db.flush()

                await self._update_user_referrals(db, backup_data)

                assoc_tables, assoc_records = await self._restore_association_tables(
                    db,
                    association_data,
                    clear_existing,
                )
                restored_tables += assoc_tables
                restored_records += assoc_records

                await db.commit()

                # Синхронизируем PostgreSQL sequences после ORM-восстановления,
                # чтобы auto-increment ID не конфликтовали с восстановленными данными
                try:
                    await sync_postgres_sequences()
                    logger.info('🔢 Последовательности PostgreSQL синхронизированы')
                except Exception as seq_err:
                    logger.warning('⚠️ Не удалось синхронизировать sequences', error=seq_err)

            except Exception as exc:
                await db.rollback()
                logger.error('Ошибка при восстановлении', exc=exc)
                raise

        return restored_tables, restored_records

    async def _restore_from_legacy(
        self,
        backup_path: Path,
        clear_existing: bool,
    ) -> tuple[bool, str]:
        if backup_path.suffix == '.gz':
            async with aiofiles.open(backup_path, 'rb') as f:
                compressed_data = await f.read()
                uncompressed_data = gzip.decompress(compressed_data).decode('utf-8')
                backup_structure = json_lib.loads(uncompressed_data)
        else:
            async with aiofiles.open(backup_path, encoding='utf-8') as f:
                file_content = await f.read()
                backup_structure = json_lib.loads(file_content)

        metadata = backup_structure.get('metadata', {})
        backup_data = backup_structure.get('data', {})
        association_data = backup_structure.get('associations', {})
        file_snapshots = backup_structure.get('files', {})

        try:
            restored_tables, restored_records = await self._restore_database_payload(
                backup_data,
                association_data,
                metadata,
                clear_existing,
            )
        except ValueError as exc:
            return False, str(exc)

        if file_snapshots:
            restored_files = await self._restore_file_snapshots(file_snapshots)
            if restored_files:
                logger.info('📁 Восстановлено файлов конфигурации', restored_files=restored_files)

        self._invalidate_restored_caches()

        message = (
            f'✅ Восстановление завершено!\n'
            f'📊 Таблиц: {restored_tables}\n'
            f'📈 Записей: {restored_records:,}\n'
            f'📅 Дата бекапа: {metadata.get("timestamp", "неизвестно")}'
        )

        logger.info(message)
        return True, message

    async def _restore_users_without_referrals(self, db: AsyncSession, backup_data: dict, models_by_table: dict):
        users_data = backup_data.get('users', [])
        if not users_data:
            return

        logger.info('👥 Восстанавливаем пользователей без реферальных связей', users_data_count=len(users_data))

        User = models_by_table['users']

        for user_data in users_data:
            try:
                processed_data = self._process_record_data(user_data, User, 'users')
                processed_data['referred_by_id'] = None

                if 'id' in processed_data:
                    existing_user = await db.execute(select(User).where(User.id == processed_data['id']))
                    existing = existing_user.scalar_one_or_none()

                    if existing:
                        try:
                            async with db.begin_nested():
                                for key, value in processed_data.items():
                                    if key != 'id':
                                        setattr(existing, key, value)
                                await db.flush()
                        except IntegrityError:
                            db.expire(existing)
                            logger.warning(
                                'Конфликт уникального ключа при обновлении пользователя, пропускаем',
                                user_id=processed_data.get('id'),
                                telegram_id=processed_data.get('telegram_id'),
                            )
                            continue
                    else:
                        instance = User(**processed_data)
                        try:
                            async with db.begin_nested():
                                db.add(instance)
                                await db.flush()
                        except IntegrityError:
                            logger.warning(
                                'Дубликат пользователя, пропускаем',
                                processed_data=processed_data.get('id'),
                                processed_data_2=processed_data.get('telegram_id'),
                            )
                            continue
                else:
                    instance = User(**processed_data)
                    try:
                        async with db.begin_nested():
                            db.add(instance)
                            await db.flush()
                    except IntegrityError:
                        logger.warning(
                            'Дубликат пользователя, пропускаем',
                            processed_data=processed_data.get('telegram_id'),
                        )
                        continue

            except Exception as e:
                logger.error('Ошибка при восстановлении пользователя', error=e)
                raise

        try:
            async with db.begin_nested():
                await db.flush()
        except IntegrityError as e:
            logger.warning('IntegrityError при flush пользователей, savepoint откачен', e=e)
        logger.info('✅ Пользователи без реферальных связей восстановлены')

    async def _update_user_referrals(self, db: AsyncSession, backup_data: dict):
        users_data = backup_data.get('users', [])
        if not users_data:
            return

        logger.info('🔗 Обновляем реферальные связи пользователей')

        for user_data in users_data:
            try:
                referred_by_id = user_data.get('referred_by_id')
                user_id = user_data.get('id')

                if referred_by_id and user_id:
                    referrer_result = await db.execute(select(User).where(User.id == referred_by_id))
                    referrer = referrer_result.scalar_one_or_none()

                    if referrer:
                        user_result = await db.execute(select(User).where(User.id == user_id))
                        user = user_result.scalar_one_or_none()

                        if user:
                            user.referred_by_id = referred_by_id
                        else:
                            logger.warning('Пользователь не найден для обновления реферальной связи', user_id=user_id)
                    else:
                        logger.warning(
                            'Реферер не найден для пользователя', referred_by_id=referred_by_id, user_id=user_id
                        )

            except Exception as e:
                logger.error('Ошибка при обновлении реферальной связи', error=e)
                continue

        await db.flush()
        logger.info('✅ Реферальные связи обновлены')

    def _process_record_data(self, record_data: dict, model, table_name: str) -> dict:
        processed_data = {}

        for key, value in record_data.items():
            if value is None:
                processed_data[key] = None
                continue

            column = getattr(model.__table__.columns, key, None)
            if column is None:
                logger.warning('Колонка не найдена в модели', key=key, table_name=table_name)
                continue

            column_type_str = str(column.type).upper()

            if ('DATETIME' in column_type_str or 'TIMESTAMP' in column_type_str) and isinstance(value, str):
                try:
                    if 'T' in value:
                        processed_data[key] = datetime.fromisoformat(value.replace('Z', '+00:00'))
                    else:
                        processed_data[key] = datetime.strptime(value, '%Y-%m-%d %H:%M:%S').replace(tzinfo=UTC)
                except (ValueError, TypeError) as e:
                    logger.warning('Не удалось парсить дату для поля', value=value, key=key, error=e)
                    processed_data[key] = datetime.now(UTC)
            elif column_type_str == 'TIME' and isinstance(value, str):
                try:
                    processed_data[key] = dt_time.fromisoformat(value)
                except (ValueError, TypeError) as e:
                    logger.warning('Не удалось парсить время для поля', value=value, key=key, error=e)
                    processed_data[key] = dt_time(hour=12, minute=0)
            elif column_type_str == 'DATE' and isinstance(value, str):
                try:
                    processed_data[key] = dt_date.fromisoformat(value)
                except (ValueError, TypeError) as e:
                    logger.warning('Не удалось парсить дату для поля', value=value, key=key, error=e)
                    processed_data[key] = None
            elif ('BOOLEAN' in column_type_str or 'BOOL' in column_type_str) and isinstance(value, str):
                processed_data[key] = value.lower() in ('true', '1', 'yes', 'on')
            elif (
                'INTEGER' in column_type_str or 'INT' in column_type_str or 'BIGINT' in column_type_str
            ) and isinstance(value, str):
                try:
                    processed_data[key] = int(value)
                except ValueError:
                    processed_data[key] = 0
            elif (
                'FLOAT' in column_type_str or 'REAL' in column_type_str or 'NUMERIC' in column_type_str
            ) and isinstance(value, str):
                try:
                    processed_data[key] = float(value)
                except ValueError:
                    processed_data[key] = 0.0
            elif 'JSON' in column_type_str:
                if isinstance(value, str) and value.strip():
                    try:
                        processed_data[key] = json_lib.loads(value)
                    except (ValueError, TypeError):
                        processed_data[key] = value
                elif isinstance(value, (list, dict)):
                    processed_data[key] = value
                else:
                    processed_data[key] = None
            else:
                processed_data[key] = value

        return processed_data

    def _get_primary_key_columns(self, model) -> list[str]:
        return [col.name for col in model.__table__.columns if col.primary_key]

    async def _export_association_tables(self, db: AsyncSession) -> dict[str, list[dict[str, Any]]]:
        association_data: dict[str, list[dict[str, Any]]] = {}

        for table_name, table_obj in self.association_tables.items():
            try:
                logger.info('📊 Экспортируем таблицу связей', table_name=table_name)
                result = await db.execute(select(table_obj))
                rows = result.mappings().all()
                association_data[table_name] = [dict(row) for row in rows]
                logger.info('✅ Экспортировано связей из таблицы', rows_count=len(rows), table_name=table_name)
            except Exception as e:
                logger.error('Ошибка экспорта таблицы связей', table_name=table_name, error=e)

        return association_data

    async def _restore_association_tables(
        self, db: AsyncSession, association_data: dict[str, list[dict[str, Any]]], clear_existing: bool
    ) -> tuple[int, int]:
        if not association_data:
            return 0, 0

        restored_tables = 0
        restored_records = 0

        for table_name, table_obj in self.association_tables.items():
            if table_name not in association_data:
                continue
            col_names = [col.name for col in table_obj.columns]
            restored = await self._restore_association_table(
                db, table_obj, table_name, association_data[table_name], clear_existing, col_names
            )
            restored_tables += 1
            restored_records += restored

        return restored_tables, restored_records

    async def _restore_association_table(
        self,
        db: AsyncSession,
        table_obj,
        table_name: str,
        records: list[dict[str, Any]],
        clear_existing: bool,
        col_names: list[str],
    ) -> int:
        if not records:
            return 0

        if clear_existing:
            await db.execute(table_obj.delete())

        restored = 0

        for record in records:
            values = {col: record.get(col) for col in col_names}

            if any(v is None for v in values.values()):
                logger.warning('Пропущена некорректная запись', table_name=table_name, record=record)
                continue

            try:
                first_col = col_names[0]
                exists_stmt = (
                    select(table_obj.c[first_col])
                    .where(*[table_obj.c[col] == values[col] for col in col_names])
                    .limit(1)
                )
                existing = await db.execute(exists_stmt)

                if existing.scalar_one_or_none() is not None:
                    logger.debug('Запись уже существует', table_name=table_name, values=values)
                    continue

                try:
                    async with db.begin_nested():
                        await db.execute(table_obj.insert().values(**values))
                    restored += 1
                except IntegrityError:
                    logger.warning('Пропускаем связь (FK или дубликат)', table_name=table_name, values=values)
                    continue
            except Exception as e:
                logger.error('Ошибка при восстановлении связи', table_name=table_name, values=values, e=e)
                raise

        return restored

    async def _restore_table_records(
        self, db: AsyncSession, model, table_name: str, records: list[dict[str, Any]], clear_existing: bool
    ) -> int:
        restored_count = 0

        if table_name == RafflePiiKey.__tablename__:
            # Ключи анкет не перезаписываются: строки бэкапа, которых нет, добавляются
            # только для расшифровки (pii.merge_restored_keys). Значения не логируются.
            from app.services.raffle import pii

            return await pii.merge_restored_keys(db, records)

        # Кешируем существующие tariff_id для проверки FK
        existing_tariff_ids = set()
        if table_name == 'subscriptions':
            try:
                result = await db.execute(select(Tariff.id))
                existing_tariff_ids = {row[0] for row in result.fetchall()}
                logger.info(
                    '📋 Найдено существующих тарифов для валидации FK',
                    existing_tariff_ids_count=len(existing_tariff_ids),
                )
            except Exception as e:
                logger.warning('⚠️ Не удалось получить список тарифов', error=e)

        for record_data in records:
            try:
                processed_data = self._process_record_data(record_data, model, table_name)

                # Валидация FK для subscriptions.tariff_id
                if table_name == 'subscriptions' and 'tariff_id' in processed_data:
                    tariff_id = processed_data.get('tariff_id')
                    if tariff_id is not None and tariff_id not in existing_tariff_ids:
                        logger.warning(
                            '⚠️ Тариф не найден, устанавливаем tariff_id=NULL для подписки', tariff_id=tariff_id
                        )
                        processed_data['tariff_id'] = None

                pk_cols = self._get_primary_key_columns(model)

                if pk_cols and all(col in processed_data for col in pk_cols):
                    where_clause = [getattr(model, col) == processed_data[col] for col in pk_cols]
                    existing_record = await db.execute(select(model).where(*where_clause))
                    existing = existing_record.scalar_one_or_none()

                    if existing:
                        try:
                            async with db.begin_nested():
                                for key, value in processed_data.items():
                                    if key not in pk_cols:
                                        setattr(existing, key, value)
                                await db.flush()
                        except IntegrityError:
                            db.expire(existing)
                            logger.warning(
                                'Конфликт уникального ключа при обновлении записи, пропускаем',
                                table_name=table_name,
                                pk={col: processed_data.get(col) for col in pk_cols},
                            )
                            continue
                    else:
                        instance = model(**processed_data)
                        try:
                            async with db.begin_nested():
                                db.add(instance)
                                await db.flush()
                        except IntegrityError:
                            # Unique constraint conflict — record exists with different PK
                            logger.warning(
                                'Дубликат по уникальному ключу в %s (PK=%s), пропускаем',
                                table_name,
                                {col: processed_data.get(col) for col in pk_cols},
                            )
                            continue
                else:
                    instance = model(**processed_data)
                    db.add(instance)

                restored_count += 1

            except Exception as e:
                logger.error('Ошибка восстановления записи в таблицу', table_name=table_name, error=e)
                # Ключи и анкеты розыгрышей в журнал не попадают (секреты и ПДн).
                if table_name in _REDACTED_RESTORE_TABLES:
                    logger.error('Проблемные данные скрыты', table_name=table_name)
                else:
                    logger.error('Проблемные данные', record_data=record_data)
                raise

        return restored_count

    async def _clear_database_tables(self, db: AsyncSession, backup_data: dict[str, Any] | None = None):
        # Все таблицы, которые нужно очистить при восстановлении.
        # TRUNCATE CASCADE автоматически обработает FK зависимости,
        # поэтому порядок не критичен, но перечисляем все для полноты.
        all_tables = [
            # --- Association tables ---
            'server_squad_promo_groups',
            'tariff_promo_groups',
            'payment_method_promo_groups',
            # --- Polls ---
            'poll_answers',
            'poll_responses',
            'poll_options',
            'poll_questions',
            'polls',
            # --- Wheel ---
            'wheel_spins',
            'wheel_prizes',
            'wheel_configs',
            # --- Contests ---
            'contest_attempts',
            'contest_rounds',
            'contest_templates',
            'referral_contest_virtual_participants',
            'referral_contest_events',
            'referral_contests',
            # --- Webhooks ---
            'webhook_deliveries',
            'webhooks',
            # --- Promo offers ---
            'promo_offer_logs',
            'promo_offer_templates',
            'subscription_temporary_access',
            # --- User engagement ---
            'subscription_events',
            'traffic_purchases',
            'user_promo_groups',
            'withdrawal_requests',
            # --- Support extras ---
            'ticket_notifications',
            'button_click_logs',
            # --- Payment providers ---
            'heleket_payments',
            'wata_payments',
            'platega_payments',
            'cloudpayments_payments',
            'freekassa_payments',
            'kassa_ai_payments',
            'riopay_payments',
            'severpay_payments',
            'rollypay_payments',
            'overpay_payments',
            'aurapay_payments',
            'etoplatezhi_payments',
            'antilopay_payments',
            'payhot_payments',
            'anore_payments',
            'tabpay_payments',
            'paritypay_payments',
            'cispay_payments',
            'cashera_payments',
            'donut_payments',
            'jupiter_payments',
            'lava_payments',
            'apple_transactions',
            'saved_payment_methods',
            # --- Content/config ---
            'pinned_messages',
            'main_menu_buttons',
            'menu_layout_history',
            'faq_pages',
            'faq_settings',
            'privacy_policies',
            'public_offers',
            'recurrent_payments',
            'payment_method_configs',
            'email_templates',
            'info_pages',
            # --- News ---
            'news_articles',
            'news_categories',
            'news_tags',
            # --- Landing / Guest purchases ---
            'guest_purchases',
            'landing_pages',
            # --- Yandex analytics ---
            'yandex_client_id_map',
            # --- Support ---
            'support_audit_logs',
            'ticket_messages',
            'tickets',
            'cabinet_refresh_tokens',
            # --- Campaigns ---
            'advertising_campaign_registrations',
            'advertising_campaigns',
            # --- Subscriptions ---
            'subscription_servers',
            'sent_notifications',
            'discount_offers',
            'user_messages',
            'broadcast_history',
            'subscription_conversions',
            'referral_earnings',
            # Правила уровней — тоже часть восстанавливаемого состояния. Без
            # очистки восстановление «с заменой» оставило бы правила приёмника,
            # и программа платила бы по чужой конфигурации при своей истории.
            'referral_reward_levels',
            'promocode_uses',
            'admin_test_payments',
            # raffle_pii_keys не очищается: ключи анкет восстановление не удаляет.
            'raffle_pd_consent_pages',
            'yookassa_payments',
            'cryptobot_payments',
            'mulenpay_payments',
            'pal24_payments',
            'transactions',
            'welcome_texts',
            'subscriptions',
            'promocodes',
            # --- RBAC / Admin (FK → users, must be before users) ---
            'access_policies',
            'user_roles',
            'admin_audit_log',
            'admin_roles',
            # --- Channels / Partners ---
            'partner_applications',
            'required_channels',
            'user_channel_subscriptions',
            # --- Core ---
            'users',
            'promo_groups',
            'tariffs',
            'server_squads',
            'squads',
            'service_rules',
            'system_settings',
            'web_api_tokens',
            'monitoring_logs',
        ]

        # Таблицы, которые не нужно очищать если в бекапе нет данных для них
        # (чтобы сохранить существующие настройки)
        preserve_if_no_backup = {'tariffs', 'promo_groups', 'server_squads', 'squads'}

        # Фильтруем таблицы, которые нужно сохранить
        tables_to_truncate = []
        for table_name in all_tables:
            if backup_data and table_name in preserve_if_no_backup:
                if not backup_data.get(table_name):
                    logger.info('⏭️ Пропускаем очистку (нет данных в бекапе)', table_name=table_name)
                    continue
            tables_to_truncate.append(table_name)

        if not tables_to_truncate:
            return

        # TRUNCATE CASCADE requires ACCESS EXCLUSIVE locks on all affected tables
        # and can take a long time with 80+ tables. The main engine has command_timeout=30s
        # which is too short. Use a dedicated connection with extended timeouts.
        from app.database.database import DATABASE_URL

        truncate_engine = create_async_engine(
            DATABASE_URL,
            connect_args={
                'server_settings': {
                    'statement_timeout': '300000',  # 5 минут
                    'lock_timeout': '120000',  # 2 минуты ожидания блокировок
                },
                'command_timeout': 300,
            },
            poolclass=NullPool,
        )
        try:
            tables_str = ', '.join(tables_to_truncate)
            async with truncate_engine.begin() as conn:
                # Free table locks held by the live app so TRUNCATE doesn't wait out
                # lock_timeout and fail with LockNotAvailableError (#649289).
                await _terminate_competing_backends(conn)
                await conn.execute(text(f'TRUNCATE {tables_str} RESTART IDENTITY CASCADE'))
            logger.info('🗑️ Очищены все таблицы', tables_count=len(tables_to_truncate))
        except Exception as e:
            logger.error('❌ Ошибка TRUNCATE CASCADE, пробуем поштучно', error=e)
            # The most common cause is lock contention with the live app. Free the locks
            # once before the per-table retries (no point repeating it per table — killed
            # sessions reconnect, and re-killing 80× just thrashes).
            try:
                async with truncate_engine.begin() as conn:
                    await _terminate_competing_backends(conn)
            except Exception as term_err:
                logger.warning('Не удалось завершить сессии перед поштучной очисткой', error=term_err)
            # Fallback: поштучная очистка, каждая в отдельном соединении
            # чтобы PendingRollbackError не каскадировал на остальные таблицы
            failed_tables = []
            for table_name in tables_to_truncate:
                try:
                    async with truncate_engine.begin() as conn:
                        await conn.execute(text(f'TRUNCATE {table_name} CASCADE'))
                    logger.info('🗑️ Очищена таблица', table_name=table_name)
                except Exception as table_err:
                    logger.warning('⚠️ Не удалось очистить таблицу', table_name=table_name, error=table_err)
                    failed_tables.append(table_name)
            if failed_tables:
                logger.warning(
                    '⚠️ Не удалось очистить таблицы',
                    failed_tables=failed_tables,
                    count=len(failed_tables),
                )
        finally:
            await truncate_engine.dispose()

    async def _collect_file_snapshots(self) -> dict[str, dict[str, Any]]:
        return {}

    async def _restore_file_snapshots(self, file_snapshots: dict[str, dict[str, Any]]) -> int:
        return 0

    @staticmethod
    def _build_corrupted_backup_entry(backup_file: Path, file_stats: os.stat_result, *, reason: str) -> dict[str, Any]:
        """Build a list-entry placeholder for a backup file we can't read."""
        return {
            'filename': backup_file.name,
            'filepath': str(backup_file),
            'timestamp': datetime.fromtimestamp(file_stats.st_mtime, tz=UTC).isoformat(),
            'tables_count': '?',
            'total_records': '?',
            'compressed': backup_file.suffix == '.gz',
            'file_size_bytes': file_stats.st_size,
            'file_size_mb': round(file_stats.st_size / 1024 / 1024, 2),
            'created_by': None,
            'database_type': 'unknown',
            'version': 'unknown',
            'error': reason,
            'corrupted': True,
        }

    async def get_backup_list(self) -> list[dict[str, Any]]:
        backups = []

        try:
            for backup_file in sorted(
                await asyncio.to_thread(lambda: list(self.backup_dir.glob('backup_*'))), reverse=True
            ):
                if not await asyncio.to_thread(backup_file.is_file):
                    continue

                file_stats = await asyncio.to_thread(backup_file.stat)

                # Empty file (0 bytes) — прерванный бэкап / гонка записи. Не пытаемся
                # его открыть, иначе tarfile/gzip/json валятся с ReadError и логируют
                # ERROR (а через TelegramNotifierProcessor — заливают админ-чат).
                if file_stats.st_size == 0:
                    logger.warning('Skipping empty backup file', backup_file=str(backup_file))
                    backups.append(
                        self._build_corrupted_backup_entry(backup_file, file_stats, reason='Файл пуст (0 байт)')
                    )
                    continue

                try:
                    metadata: dict[str, Any] = {}

                    if self._is_archive_backup(backup_file):
                        mode = 'r:gz' if backup_file.suffixes and backup_file.suffixes[-1] == '.gz' else 'r'
                        with tarfile.open(backup_file, mode) as tar:
                            try:
                                member = tar.getmember('metadata.json')
                                with tar.extractfile(member) as meta_file:
                                    metadata = json_lib.load(meta_file)
                            except KeyError:
                                metadata = {}
                    else:
                        if backup_file.suffix == '.gz':
                            with gzip.open(backup_file, 'rt', encoding='utf-8') as f:
                                backup_structure = json_lib.load(f)
                        else:
                            with open(backup_file, encoding='utf-8') as f:
                                backup_structure = json_lib.load(f)
                        metadata = backup_structure.get('metadata', {})

                    backup_info = {
                        'filename': backup_file.name,
                        'filepath': str(backup_file),
                        'timestamp': metadata.get(
                            'timestamp', datetime.fromtimestamp(file_stats.st_mtime, tz=UTC).isoformat()
                        ),
                        'tables_count': metadata.get(
                            'tables_count', metadata.get('database', {}).get('tables_count', 0)
                        ),
                        'total_records': metadata.get(
                            'total_records', metadata.get('database', {}).get('total_records', 0)
                        ),
                        'compressed': self._is_archive_backup(backup_file) or backup_file.suffix == '.gz',
                        'file_size_bytes': file_stats.st_size,
                        'file_size_mb': round(file_stats.st_size / 1024 / 1024, 2),
                        'created_by': metadata.get('created_by'),
                        'database_type': metadata.get(
                            'database_type', metadata.get('database', {}).get('type', 'unknown')
                        ),
                        'version': metadata.get('format_version', metadata.get('version', '1.0')),
                    }

                    backups.append(backup_info)

                except (
                    tarfile.ReadError,
                    tarfile.CompressionError,
                    gzip.BadGzipFile,
                    json_lib.JSONDecodeError,
                    EOFError,
                    UnicodeDecodeError,
                ) as corruption_error:
                    # Известные классы повреждения — это не «упало», это плохой
                    # архив. Логируем как warning, чтобы не уезжало через
                    # TelegramNotifierProcessor в админ-чат на каждом list-вызове.
                    logger.warning(
                        'Backup file appears corrupted',
                        backup_file=str(backup_file),
                        error=str(corruption_error)[:200],
                        error_type=type(corruption_error).__name__,
                    )
                    backups.append(
                        self._build_corrupted_backup_entry(
                            backup_file,
                            file_stats,
                            reason=f'{type(corruption_error).__name__}: {corruption_error!s}'[:200],
                        )
                    )
                except Exception as e:
                    # Реально неожиданное — оставляем error для расследования.
                    logger.error('Ошибка чтения метаданных', backup_file=str(backup_file), error=e)
                    backups.append(
                        self._build_corrupted_backup_entry(backup_file, file_stats, reason=f'Ошибка чтения: {e!s}')
                    )

        except Exception as e:
            logger.error('Ошибка получения списка бекапов', error=e)

        return backups

    async def delete_backup(self, backup_filename: str) -> tuple[bool, str]:
        try:
            backup_path = await asyncio.to_thread((self.backup_dir / backup_filename).resolve)
            backup_dir_resolved = await asyncio.to_thread(self.backup_dir.resolve)
            if not str(backup_path).startswith(str(backup_dir_resolved) + os.sep):
                return False, '❌ Недопустимое имя файла бекапа'

            if not await asyncio.to_thread(backup_path.is_file):
                return False, f'❌ Файл бекапа не найден: {backup_filename}'

            await asyncio.to_thread(backup_path.unlink)
            message = f'✅ Бекап {backup_filename} удален'
            logger.info(message)

            return True, message

        except Exception as e:
            error_msg = f'❌ Ошибка удаления бекапа: {e!s}'
            logger.error(error_msg)
            return False, error_msg

    async def _cleanup_old_backups(self):
        try:
            backups = await self.get_backup_list()

            if len(backups) > self._settings.max_backups_keep:
                backups.sort(key=lambda x: x.get('timestamp', ''), reverse=True)

                for backup in backups[self._settings.max_backups_keep :]:
                    try:
                        await self.delete_backup(backup['filename'])
                        logger.info('🗑️ Удален старый бекап', backup=backup['filename'])
                    except Exception as e:
                        logger.error('Ошибка удаления старого бекапа', backup=backup['filename'], error=e)

        except Exception as e:
            logger.error('Ошибка очистки старых бекапов', error=e)

    async def get_backup_settings(self) -> BackupSettings:
        return self._settings

    async def update_backup_settings(self, **kwargs) -> bool:
        try:
            for key, value in kwargs.items():
                if hasattr(self._settings, key):
                    setattr(self._settings, key, value)

            if self._settings.auto_backup_enabled:
                await self.start_auto_backup()
            else:
                await self.stop_auto_backup()

            return True

        except Exception as e:
            logger.error('Ошибка обновления настроек бекапов', error=e)
            return False

    async def start_auto_backup(self):
        # Лок обязателен: без него конкурентные вызовы (6 штук на холодном
        # старте) интерливятся на await отмены старой таски, каждый создаёт
        # свой цикл, а ссылку _auto_backup_task получает только последний —
        # остальные циклы осиротевают и параллельно пишут один архив (#3030).
        async with self._scheduler_lock:
            # Дожидаемся отмены старой таски, чтобы не было двух циклов параллельно
            # во время рестарта scheduler'а после изменения BACKUP_TIME из кабинета.
            if self._auto_backup_task and not self._auto_backup_task.done():
                self._auto_backup_task.cancel()
                import contextlib

                with contextlib.suppress(asyncio.CancelledError):
                    await self._auto_backup_task

            if self._settings.auto_backup_enabled:
                next_run = self._calculate_next_backup_datetime()
                interval = self._get_backup_interval()
                self._auto_backup_task = asyncio.create_task(self._auto_backup_loop(next_run))
                logger.info(
                    '📄 Автобекапы включены, интервал: ч, ближайший запуск',
                    total_seconds=interval.total_seconds() / 3600,
                    next_run=self._format_local(next_run),
                )

    async def stop_auto_backup(self):
        async with self._scheduler_lock:
            if self._auto_backup_task and not self._auto_backup_task.done():
                self._auto_backup_task.cancel()
                import contextlib

                with contextlib.suppress(asyncio.CancelledError):
                    await self._auto_backup_task
                logger.info('ℹ️ Автобекапы остановлены')

    async def _auto_backup_loop(self, next_run: datetime | None = None):
        # Перечитываем настройки в начале цикла — на случай если admin изменил
        # BACKUP_TIME до того, как scheduler первый раз сюда зашёл.
        self.reload_settings_from_db()
        next_run = next_run or self._calculate_next_backup_datetime()

        while True:
            try:
                now = datetime.now(UTC)
                delay = (next_run - now).total_seconds()

                if delay > 0:
                    logger.info(
                        '⏰ Запланирован следующий автоматический бекап',
                        next_run=self._format_local(next_run),
                        delay=delay / 3600,
                    )
                    await asyncio.sleep(delay)
                else:
                    logger.info(
                        '⏰ Время автоматического бекапа уже наступило, запускаем немедленно',
                        next_run=self._format_local(next_run),
                    )

                logger.info('📄 Запуск автоматического бекапа...')
                success, message, _ = await self.create_backup()

                if success:
                    logger.info('✅ Автобекап завершен', message=message)
                else:
                    logger.error('❌ Ошибка автобекапа', message=message)

                # Перед расчётом следующего запуска перечитываем настройки —
                # admin мог изменить BACKUP_TIME / BACKUP_INTERVAL_HOURS из кабинета,
                # пока scheduler спал. Без этого изменения вступали в силу только
                # после рестарта бота.
                self.reload_settings_from_db()
                if not self._settings.auto_backup_enabled:
                    logger.info('ℹ️ Автобекапы отключены через настройки, останавливаем цикл')
                    break
                interval = self._get_backup_interval()
                # Skip missed slots so a stale/past next_run doesn't trigger a burst of
                # back-to-back catch-up backups (#650541).
                next_run = self._next_future_run(next_run, interval, datetime.now(UTC))

            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error('Ошибка в цикле автобекапов', error=e)
                self.reload_settings_from_db()
                interval = self._get_backup_interval()
                next_run = datetime.now(UTC) + interval

    async def _send_backup_notification(self, event_type: str, message: str, file_path: str = None):
        try:
            if not settings.is_admin_notifications_enabled():
                return

            icons = {
                'success': '✅',
                'delivery': '✅',
                'error': '❌',
                'restore_success': '🔥',
                'restore_error': '❌',
            }

            icon = icons.get(event_type, 'ℹ️')
            safe_message = html_lib.escape(message) if 'error' in event_type or event_type == 'delivery' else message
            notification_text = f'{icon} <b>СИСТЕМА БЕКАПОВ</b>\n\n{safe_message}'

            if file_path:
                notification_text += f'\n📁 <code>{Path(file_path).name}</code>'

            notification_text += f'\n\n⏰ <i>{format_local_datetime(datetime.now(UTC), "%d.%m.%Y %H:%M:%S")}</i>'

            from app.services.admin_notification_service import AdminNotificationService, NotificationCategory

            admin_service = AdminNotificationService(self.bot)
            await admin_service.send_admin_notification(notification_text, category=NotificationCategory.INFRASTRUCTURE)
        except Exception:
            logger.warning('Ошибка отправки уведомления о бекапе')

    async def _create_password_protected_archive(
        self, source: Path, password: str, temporary_files: ExitStack
    ) -> Path | None:
        def write_zip() -> Path:
            folder = temporary_files.enter_context(tempfile.TemporaryDirectory(prefix='bedolaga-delivery-'))
            destination = Path(folder) / (source.stem + '.zip')
            with pyzipper.AESZipFile(
                destination, 'w', compression=pyzipper.ZIP_DEFLATED, encryption=pyzipper.WZ_AES
            ) as output:
                output.setpassword(password.encode('utf-8'))
                output.write(source, arcname=source.name)
            return destination

        try:
            return await run_file_operation(write_zip)
        except Exception:
            return None

    async def _send_encrypted_to_chat(self, archive: Path, chat_id: int) -> DeliveryResult:
        try:
            caption = (
                '📦 <b>Резервная копия</b>\n\n'
                '🔐 <b>Архив защищён паролем</b>\n\n'
                f'⏰ <i>{format_local_datetime(datetime.now(UTC), "%d.%m.%Y %H:%M:%S")}</i>'
            )
            await self.bot.send_document(
                chat_id=chat_id,
                document=FSInputFile(str(archive)),
                caption=caption,
                parse_mode='HTML',
                message_thread_id=settings.BACKUP_SEND_TOPIC_ID or None,
            )
        except Exception:
            return DeliveryResult('Telegram', False, 'Ошибка отправки документа')
        return DeliveryResult('Telegram', True)

    async def _dispatch_encrypted(
        self, archive: Path, chat_id: int | None, targets: list[S3Target]
    ) -> list[DeliveryResult]:
        async def send_s3() -> list[DeliveryResult]:
            try:
                return await upload_to_s3(archive, targets)
            except Exception:
                return [DeliveryResult(target.name, False, 'Сбой S3') for target in targets]

        async with asyncio.TaskGroup() as group:
            telegram = group.create_task(self._send_encrypted_to_chat(archive, chat_id)) if chat_id else None
            storage = group.create_task(send_s3()) if targets else None
        results = [telegram.result()] if telegram else []
        if storage:
            results.extend(storage.result())
        return results

    async def _delivery_results(self, source: Path) -> list[DeliveryResult]:
        targets: list[S3Target] = []
        results: list[DeliveryResult] = []
        if settings.BACKUP_S3_ENABLED:
            try:
                targets, results = await asyncio.to_thread(load_s3_targets)
            except Exception:
                results = [DeliveryResult('S3', False, 'Не удалось прочитать настройки S3')]

        chat_id = settings.get_backup_send_chat_id() if self.bot and settings.is_backup_send_enabled() else None
        if settings.BACKUP_SEND_ENABLED and not chat_id and settings.BACKUP_S3_ENABLED:
            results.append(DeliveryResult('Telegram', False, 'Нет бота или чата для отправки'))
        if not chat_id and not targets:
            return results

        # Дамп содержит персональные данные и секреты. Оба канала получают только один и тот же AES ZIP.
        password = settings.get_backup_archive_password()
        if password:
            # Даже при отмене во время создания каталога он останется доступен для очистки.
            temporary_files = ExitStack()
            try:
                archive = await self._create_password_protected_archive(source, password, temporary_files)
                if archive is not None:
                    results.extend(await self._dispatch_encrypted(archive, chat_id, targets))
                    return results
            finally:
                try:
                    await run_file_operation(temporary_files.close)
                except OSError:
                    logger.warning('Не удалось удалить временный ZIP бекапа')
            reason = 'не удалось создать зашифрованный архив.'
        else:
            reason = 'задайте BACKUP_ARCHIVE_PASSWORD.'

        if not settings.BACKUP_S3_ENABLED:
            # В прежнем режиме администратору отдельно сообщаем только об отказе шифрования.
            warning = f'Бекап не отправлен в чат: {reason}'
            if not password:
                warning += ' Без пароля дамп с данными пользователей в чат не уходит.'
            await self._send_backup_notification('error', warning, str(source))
        names = (['Telegram'] if chat_id else []) + [target.name for target in targets]
        results.extend(DeliveryResult(name, False, reason) for name in names)
        return results

    async def _deliver_backup(self, source: Path, message: str) -> None:
        try:
            results = await self._delivery_results(source)
        except Exception:
            results = [DeliveryResult('Доставка', False, 'Не удалось завершить отправку')]

        lines = []
        for result in results:
            marker = '✅' if result.uploaded else '❌'
            note = f' — {result.detail}' if result.detail else ''
            lines.append(f'{marker} {result.name}{note}')
            write = logger.info if result.uploaded and not result.detail else logger.warning
            write('Доставка бекапа', target=result.name, uploaded=result.uploaded, detail=result.detail)

        if self.bot and settings.BACKUP_S3_ENABLED and lines:
            event = 'delivery' if all(result.uploaded for result in results) else 'error'
            await self._send_backup_notification(event, '\n'.join([message, *lines]), str(source))


backup_service = BackupService()
