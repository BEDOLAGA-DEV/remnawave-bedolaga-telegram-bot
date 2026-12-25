from datetime import UTC, datetime, timedelta
from typing import Any

import structlog
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.database.crud.promo_group import get_promo_group_by_id
from app.database.crud.promocode import (
    check_user_promocode_usage,
    create_promocode_use,
    get_active_discount_promocode_for_user,
    get_promocode_by_code,
)
from app.database.crud.subscription import extend_subscription, get_subscription_by_user_id
from app.database.crud.user import add_user_balance, get_user_by_id
from app.database.crud.user_promo_group import add_user_to_promo_group, has_user_promo_group
from app.database.models import PromoCode, PromoCodeType, PromoCodeUse, Subscription, SubscriptionStatus, User
from app.services.remnawave_service import RemnaWaveService
from app.services.subscription_service import SubscriptionService
from app.utils.formatters import format_days_declension


logger = structlog.get_logger(__name__)


class _SelectSubscriptionRequired(Exception):
    """Raised when multi-tariff promo requires user to select a subscription."""

    def __init__(self, eligible_subscriptions: list[dict], code: str):
        self.eligible_subscriptions = eligible_subscriptions
        self.code = code
        super().__init__('select_subscription')


class PromoCodeService:
    def __init__(self):
        self.remnawave_service = RemnaWaveService()
        self.subscription_service = SubscriptionService()

    @staticmethod
    def _format_user_log(user: User) -> str:
        """Форматирует идентификатор пользователя для логов (поддержка email-only users)."""
        if user.telegram_id:
            return str(user.telegram_id)
        if user.email:
            return f'{user.id} ({user.email})'
        return f'#{user.id}'

    @staticmethod
    async def _rollback_keeping_user_usable(db: AsyncSession, user: User | None) -> None:
        """Rollback, после которого ORM-объект юзера остаётся пригодным для вызывающего.

        ``rollback()`` экспирирует все объекты сессии — включая ``db_user`` хендлера
        (та же сессия → identity map → тот же инстанс). Без refresh последующий доступ
        к атрибутам (``db_user.language`` в error-ветке) запускает ленивую догрузку вне
        greenlet-моста и падает ``MissingGreenlet`` вместо сообщения об ошибке.
        """
        await db.rollback()
        if user is None:
            return
        try:
            await db.refresh(user)
        except Exception as refresh_error:
            # Best-effort: недоступная БД не должна маскировать исходную ошибку активации
            logger.warning('Не удалось перечитать пользователя после rollback', error=refresh_error)

    @staticmethod
    async def _refresh_after_panel_call(
        db: AsyncSession,
        user: User,
        promocode: PromoCode,
        subscription: Subscription,
        panel_result: Any,
        *,
        retry_update: bool = True,
    ) -> None:
        # Panel services can roll back the shared session and return None.
        # Promo effects have already committed: reload before reading columns
        # or continuing a combined grant, including the tariff label.
        if panel_result is None:
            await db.rollback()
        await db.refresh(user)
        await db.refresh(promocode)
        await db.refresh(subscription)
        await db.refresh(subscription, attribute_names=['tariff'])
        if panel_result is None and retry_update:
            from app.services.remnawave_retry_queue import remnawave_retry_queue

            remnawave_retry_queue.enqueue(subscription_id=subscription.id, user_id=user.id, action='update')

    async def activate_promocode(
        self, db: AsyncSession, user_id: int, code: str, *, subscription_id: int | None = None
    ) -> dict[str, Any]:
        user: User | None = None
        try:
            user = await get_user_by_id(db, user_id)
            if not user:
                return {'success': False, 'error': 'user_not_found'}

            promocode = await get_promocode_by_code(db, code)
            if not promocode:
                return {'success': False, 'error': 'not_found'}

            if not promocode.is_valid:
                if promocode.current_uses >= promocode.max_uses:
                    return {'success': False, 'error': 'used'}
                if not promocode.is_active:
                    return {'success': False, 'error': 'inactive'}
                from app.database.models import _aware

                now = datetime.now(UTC)
                aware_from = _aware(promocode.valid_from)
                if aware_from is not None and aware_from > now:
                    return {'success': False, 'error': 'not_yet_valid'}
                return {'success': False, 'error': 'expired'}

            existing_use = await check_user_promocode_usage(db, user_id, promocode.id)
            if existing_use:
                return {'success': False, 'error': 'already_used_by_user'}

            # Лимит на количество активаций за день (анти-стакинг)
            from app.database.crud.promocode import count_user_recent_activations

            recent_count = await count_user_recent_activations(db, user_id, hours=24)
            if recent_count >= 5:
                logger.warning(
                    'Promo stacking limit: user has activations in 24h',
                    _format_user_log=self._format_user_log(user),
                    recent_count=recent_count,
                )
                return {'success': False, 'error': 'daily_limit'}

            # Проверка "только для первой покупки"
            if getattr(promocode, 'first_purchase_only', False):
                if getattr(user, 'has_had_paid_subscription', False):
                    return {'success': False, 'error': 'not_first_purchase'}

            promo_terms = tuple(
                getattr(promocode, key, None)
                for key in (
                    'code',
                    'type',
                    'subscription_days',
                    'traffic_gb',
                    'balance_bonus_kopeks',
                    'tariff_id',
                    'promo_group_id',
                    'first_purchase_only',
                )
            )
            traffic_context = None
            if promocode.type == PromoCodeType.BALANCE_AND_DAYS.value and (promocode.traffic_gb or 0) > 0:
                # Migration uses its own durable transactions: run before claiming
                # the promo slot or changing days/balance in this transaction.
                try:
                    target = await self._pick_target_subscription(db, user, promocode, subscription_id)
                except _SelectSubscriptionRequired as exc:
                    return {
                        'success': False,
                        'error': 'select_subscription',
                        'eligible_subscriptions': exc.eligible_subscriptions,
                        'code': exc.code,
                    }
                except ValueError as exc:
                    if str(exc) in ('no_subscription_for_days', 'subscription_not_found'):
                        return {'success': False, 'error': str(exc)}
                    raise
                if target.traffic_limit_gb > 0:
                    from app.services.traffic_purchase_service import prepare_traffic_purchase

                    traffic_context = await prepare_traffic_purchase(db, target)

            # Consistent User → PromoCode lock order, including non-traffic
            # codes, prevents a concurrent balance code from inverting the
            # accounting preflight's User lock while claiming the same promo.
            from sqlalchemy import select

            await db.execute(select(User.id).where(User.id == user_id).with_for_update())
            await db.refresh(user, attribute_names=['has_had_paid_subscription', 'balance_kopeks'])
            await db.refresh(promocode, with_for_update=True)
            # Preflight can wait on the panel and other purchases. Re-read the
            # offer and eligibility under the same locks as its reservation.
            fresh_terms = tuple(
                getattr(promocode, key, None)
                for key in (
                    'code',
                    'type',
                    'subscription_days',
                    'traffic_gb',
                    'balance_bonus_kopeks',
                    'tariff_id',
                    'promo_group_id',
                    'first_purchase_only',
                )
            )
            if fresh_terms != promo_terms:
                return {'success': False, 'error': 'server_error'}
            if not promocode.is_valid:
                if promocode.current_uses >= promocode.max_uses:
                    return {'success': False, 'error': 'used'}
                if not promocode.is_active:
                    return {'success': False, 'error': 'inactive'}
                from app.database.models import _aware

                valid_from = _aware(promocode.valid_from)
                error = 'not_yet_valid' if valid_from and valid_from > datetime.now(UTC) else 'expired'
                return {'success': False, 'error': error}
            if getattr(promocode, 'first_purchase_only', False) and user.has_had_paid_subscription:
                return {'success': False, 'error': 'not_first_purchase'}
            if await count_user_recent_activations(db, user_id, hours=24) >= 5:
                return {'success': False, 'error': 'daily_limit'}
            balance_before_kopeks = user.balance_kopeks

            # Резервируем запись использования ДО применения эффектов (защита от race condition)
            promo_use = await create_promocode_use(db, promocode.id, user_id)
            if promo_use is None:
                return {'success': False, 'error': 'already_used_by_user'}
            promo_use_id = promo_use.id
            promocode_id = promocode.id

            # Atomically CLAIM a usage slot before applying any effect. The conditional
            # UPDATE (current_uses < max_uses) takes a row lock, so concurrent activations
            # by DIFFERENT users can never push current_uses past max_uses (cross-user
            # TOCTOU). Claiming up-front (rather than after effects) also guarantees the
            # counter and the effect are committed together: the effect helpers below
            # commit internally, flushing this increment in the same transaction, so the
            # counter can never be skipped after an effect already landed.
            from sqlalchemy import update as sql_update

            claim = await db.execute(
                sql_update(PromoCode)
                .where(PromoCode.id == promocode.id, PromoCode.current_uses < PromoCode.max_uses)
                .values(current_uses=PromoCode.current_uses + 1)
            )
            if claim.rowcount == 0:
                # Lost the race / fully used between the is_valid read and now.
                await self._rollback_keeping_user_usable(db, user)
                return {'success': False, 'error': 'used'}

            deferred_transactions = []
            try:
                result_description = await self._apply_promocode_effects(
                    db,
                    user,
                    promocode,
                    subscription_id=subscription_id,
                    traffic_context=traffic_context,
                    deferred_transactions=deferred_transactions,
                )
            except _SelectSubscriptionRequired as e:
                # Мульти-тариф: нужен выбор подписки — откатываем резерв И claim инкремента.
                await self._rollback_keeping_user_usable(db, user)
                return {
                    'success': False,
                    'error': 'select_subscription',
                    'eligible_subscriptions': e.eligible_subscriptions,
                    'code': e.code,
                }
            except ValueError as e:
                error_key = str(e)
                if error_key == 'trial_provisioning_failed':
                    from sqlalchemy import delete as sql_delete

                    # Trial creation committed the reservation and counter before
                    # provisioning. Commit its staged deletion together with an
                    # exact compensation, preserving other users' claimed slots.
                    released = await db.execute(
                        sql_delete(PromoCodeUse).where(
                            PromoCodeUse.id == promo_use_id,
                            PromoCodeUse.promocode_id == promocode_id,
                            PromoCodeUse.user_id == user_id,
                        )
                    )
                    if released.rowcount:
                        await db.execute(
                            sql_update(PromoCode)
                            .where(PromoCode.id == promocode_id, PromoCode.current_uses > 0)
                            .values(current_uses=PromoCode.current_uses - 1)
                        )
                    await db.commit()
                    await db.refresh(user)
                else:
                    await self._rollback_keeping_user_usable(db, user)
                if error_key in (
                    'active_discount_exists',
                    'no_subscription_for_days',
                    'subscription_not_found',
                    'trial_subscription_exists',
                    'trial_provisioning_failed',
                    'traffic_not_applicable',
                ):
                    return {'success': False, 'error': error_key}
                raise
            balance_after_kopeks = user.balance_kopeks

            if (
                promocode.type in (PromoCodeType.SUBSCRIPTION_DAYS.value, PromoCodeType.BALANCE_AND_DAYS.value)
                and promocode.subscription_days > 0
            ):
                from app.utils.user_utils import mark_user_as_had_paid_subscription

                await mark_user_as_had_paid_subscription(db, user)

                logger.info(
                    '🎯 Пользователь получил платную подписку через промокод',
                    _format_user_log=self._format_user_log(user),
                    code=code,
                )

            # Assign promo group if promocode has one
            if promocode.promo_group_id:
                try:
                    # Check if user already has this promo group
                    has_group = await has_user_promo_group(db, user_id, promocode.promo_group_id)

                    if not has_group:
                        # Get promo group details
                        promo_group = await get_promo_group_by_id(db, promocode.promo_group_id)

                        if promo_group:
                            # Add promo group to user
                            await add_user_to_promo_group(
                                db, user_id, promocode.promo_group_id, assigned_by='promocode', commit=False
                            )

                            logger.info(
                                '🎯 Пользователю назначена промогруппа через промокод',
                                _format_user_log=self._format_user_log(user),
                                promo_group_name=promo_group.name,
                                priority=promo_group.priority,
                                code=code,
                            )

                            # Add to result description
                            result_description += f'\n🎁 Назначена промогруппа: {promo_group.name}'
                        else:
                            logger.warning(
                                '⚠️ Промогруппа ID не найдена для промокода',
                                promo_group_id=promocode.promo_group_id,
                                code=code,
                            )
                    else:
                        logger.info(
                            'ℹ️ Пользователь уже состоит в промогруппе',
                            _format_user_log=self._format_user_log(user),
                            promo_group_id=promocode.promo_group_id,
                        )
                except Exception as pg_error:
                    logger.error(
                        '❌ Ошибка назначения промогруппы для пользователя при активации промокода',
                        _format_user_log=self._format_user_log(user),
                        code=code,
                        pg_error=pg_error,
                    )
                    # Don't fail the whole promocode activation if promo group assignment fails

            # The usage slot was already claimed atomically up-front (see above); just
            # commit whatever is still staged (effects that used commit=False, promo-group
            # assignment, the paid-subscription flag). The effect helpers may have already
            # committed, in which case this is a harmless no-op.
            await db.commit()

            if traffic_context is not None:
                # The grant, usage slot, days and balance are now durable. Delivery
                # failure must only schedule a fresh projection, never re-grant.
                from app.database.crud.transaction import emit_transaction_side_effects
                from app.database.models import TransactionType

                for transaction in deferred_transactions:
                    await emit_transaction_side_effects(
                        db,
                        transaction,
                        amount_kopeks=transaction.amount_kopeks,
                        user_id=user_id,
                        type=TransactionType.DEPOSIT,
                        description=transaction.description,
                    )
                target = traffic_context[0]
                target_id = target.id
                days = promocode.subscription_days
                try:
                    from app.services.traffic_purchase_service import finish_traffic_purchase

                    await finish_traffic_purchase(db, target)
                except Exception as recurring_error:
                    logger.warning('Traffic promo committed; recurring sync failed', error=recurring_error)
                try:
                    panel_result = await self.subscription_service.update_remnawave_user(db, target)
                    await self._refresh_after_panel_call(db, user, promocode, target, panel_result)
                except Exception as panel_error:
                    from app.services.remnawave_retry_queue import remnawave_retry_queue

                    remnawave_retry_queue.enqueue(subscription_id=target_id, user_id=user_id, action='update')
                    await self._rollback_keeping_user_usable(db, user)
                    await db.refresh(promocode)
                    logger.warning('Traffic promo committed; panel delivery queued', error=panel_error)
                if days > 0:
                    try:
                        from app.services.payment.lava import shift_lava_next_charge_after_manual_extension

                        await shift_lava_next_charge_after_manual_extension(db, target_id, days)
                    except Exception as lava_error:
                        logger.warning('Failed to shift Lava next charge after promo', error=lava_error)

            logger.info('✅ Пользователь активировал промокод', _format_user_log=self._format_user_log(user), code=code)

            await db.refresh(promocode)
            promocode_data = {
                'code': promocode.code,
                'type': promocode.type,
                'balance_bonus_kopeks': promocode.balance_bonus_kopeks,
                'subscription_days': promocode.subscription_days,
                'max_uses': promocode.max_uses,
                'current_uses': promocode.current_uses,
                'valid_until': promocode.valid_until,
                'promo_group_id': promocode.promo_group_id,
            }

            return {
                'success': True,
                'description': result_description,
                'promocode': promocode_data,
                'balance_before_kopeks': balance_before_kopeks,
                'balance_after_kopeks': balance_after_kopeks,
            }

        except Exception as e:
            logger.error('Ошибка активации промокода для пользователя', code=code, user_id=user_id, error=e)
            await self._rollback_keeping_user_usable(db, user)
            return {'success': False, 'error': 'server_error'}

    async def _pick_target_subscription(
        self,
        db: AsyncSession,
        user: User,
        promocode: PromoCode,
        subscription_id: int | None,
    ) -> Subscription:
        """Подписка, к которой применяются бонусы промокода: дни и трафик.

        В мультитарифе подходящих может быть несколько — тогда просим
        пользователя выбрать: угадывать нельзя, бонус уйдёт не туда.
        Код ошибки общий с днями — снаружи он уже переведён как
        «нужна активная или истёкшая подписка», что верно и для трафика.
        """
        if settings.is_multi_tariff_enabled():
            from app.database.crud.subscription import (
                get_active_subscriptions_by_user_id,
                get_all_subscriptions_by_user_id,
            )

            active_subs = await get_active_subscriptions_by_user_id(db, user.id)
            if not active_subs:
                # Parity with classic/single mode, which extend the primary sub
                # via get_subscription_by_user_id (ANY status — incl. EXPIRED and
                # DISABLED). get_active_* excludes both, so a lapsed multi-tariff
                # user would hit no_subscription_for_days despite the explicit
                # "active or expired" promise. extend_subscription revives
                # EXPIRED/DISABLED→ACTIVE, so fall back to those here too (full
                # parity with classic/single, which already revive DISABLED).
                all_subs = await get_all_subscriptions_by_user_id(db, user.id)
                active_subs = [
                    s
                    for s in all_subs
                    if s.status in (SubscriptionStatus.EXPIRED.value, SubscriptionStatus.DISABLED.value)
                ]
        else:
            single_sub = await get_subscription_by_user_id(db, user.id)
            active_subs = [single_sub] if single_sub else []

        if not active_subs:
            raise ValueError('no_subscription_for_days')

        # Multi-tariff: require subscription selection if >1 non-daily subscriptions
        non_daily = [s for s in active_subs if not (s.tariff and getattr(s.tariff, 'is_daily', False))]
        eligible = non_daily or active_subs

        if subscription_id:
            target_sub = next((s for s in eligible if s.id == subscription_id), None)
            if not target_sub:
                raise ValueError('subscription_not_found')
        elif len(eligible) == 1:
            target_sub = eligible[0]
        elif len(eligible) > 1 and settings.is_multi_tariff_enabled():
            # Need user to choose — raise with eligible subscriptions list
            raise _SelectSubscriptionRequired(
                eligible_subscriptions=[
                    {'id': s.id, 'tariff_name': s.tariff.name if s.tariff else f'#{s.id}', 'days_left': s.days_left}
                    for s in eligible
                ],
                code=promocode.code,
            )
        # Prefer non-daily subscription with most days remaining
        elif eligible:
            target_sub = max(eligible, key=lambda s: s.days_left)
        else:
            # eligible = non_daily or active_subs, active_subs is guaranteed non-empty (guard above)
            # This branch is unreachable, but defend against future changes
            raise ValueError('no_subscription_for_days')
        return target_sub

    async def _send_to_panel(self, call, db: AsyncSession, subscription: Subscription):
        """Отправить уже сохранённый бонус в панель. Исключение — такой же отказ, как ``None``.

        Дни и трафик к этому моменту записаны; исключение наружу прервало бы активацию
        и оставило человека без остальных бонусов того же кода.
        """
        try:
            return await call(db, subscription)
        except Exception as error:
            logger.warning('Panel did not accept a promo code bonus', error=error)
            return None

    async def _apply_promocode_effects(
        self,
        db: AsyncSession,
        user: User,
        promocode: PromoCode,
        *,
        subscription_id: int | None = None,
        traffic_context: tuple[Subscription, Any] | None = None,
        deferred_transactions: list | None = None,
    ) -> str:
        """
        Применяет эффекты промокода к пользователю.

        Args:
            db: Сессия базы данных
            user: Пользователь
            promocode: Промокод

        Returns:
            Описание примененных эффектов

        Raises:
            ValueError: Если у пользователя уже есть активная скидка (для DISCOUNT типа)
        """
        effects = []

        # Обработка DISCOUNT типа (одноразовая скидка)
        if promocode.type == PromoCodeType.DISCOUNT.value:
            # Проверка на наличие активной скидки
            current_discount = getattr(user, 'promo_offer_discount_percent', 0) or 0
            expires_at = getattr(user, 'promo_offer_discount_expires_at', None)

            # Если есть активная скидка (процент > 0 и срок не истек)
            if current_discount > 0:
                if expires_at is None or expires_at > datetime.now(UTC):
                    logger.warning(
                        '⚠️ Пользователь попытался активировать промокод, но у него уже есть активная скидка',
                        _format_user_log=self._format_user_log(user),
                        code=promocode.code,
                        current_discount=current_discount,
                        expires_at=expires_at,
                    )
                    raise ValueError('active_discount_exists')

            # balance_bonus_kopeks хранит процент скидки (1-100)
            discount_percent = promocode.balance_bonus_kopeks
            # subscription_days хранит срок действия скидки в часах (0 = бессрочно до первой покупки)
            discount_hours = promocode.subscription_days

            # Устанавливаем процент скидки
            user.promo_offer_discount_percent = discount_percent
            user.promo_offer_discount_source = f'promocode:{promocode.code}'

            # Устанавливаем срок действия скидки
            if discount_hours > 0:
                user.promo_offer_discount_expires_at = datetime.now(UTC) + timedelta(hours=discount_hours)
                effects.append(f'💸 Получена скидка {discount_percent}% (действует {discount_hours} ч.)')
            else:
                # 0 часов = бессрочно до первой покупки
                user.promo_offer_discount_expires_at = None
                effects.append(f'💸 Получена скидка {discount_percent}% до первой покупки')

            await db.flush()

            logger.info(
                '✅ Пользователю назначена скидка по промокоду',
                _format_user_log=self._format_user_log(user),
                discount_percent=discount_percent,
                discount_hours=discount_hours,
                code=promocode.code,
            )

        # Блок дней идёт ПЕРЕД балансом: дни могут прерваться исключением (нет
        # подписки, выбор подписки в мульти-тарифе) с rollback'ом всей активации,
        # а add_user_balance коммитит внутри себя. Для комбинированного
        # BALANCE_AND_DAYS обратный порядок дарил бы баланс при откате записи
        # использования — повторная активация задваивала бы бонус. Для одиночных
        # типов порядок безразличен (типы взаимоисключающие).
        # Подписку выбираем один раз на активацию: её делят дни и трафик.
        target_sub: Subscription | None = traffic_context[0] if traffic_context is not None else None

        if (
            promocode.type in (PromoCodeType.SUBSCRIPTION_DAYS.value, PromoCodeType.BALANCE_AND_DAYS.value)
            and promocode.subscription_days > 0
        ):
            if target_sub is None:
                target_sub = await self._pick_target_subscription(db, user, promocode, subscription_id)
            # NB: a days-promocode is a FREE grant, not a purchase — do NOT flip
            # is_trial here (bug #629889 class). Converting a trial to is_trial=False
            # without a charge un-gated it from try_auto_extend_expired_after_topup,
            # so once the promo days lapsed the trial silently became a self-renewing
            # paid subscription. extend_subscription already promotes TRIAL→ACTIVE
            # status on its own (and never touches is_trial when called without a
            # tariff_id), so the promo days still apply while the subscription
            # correctly stays a trial and remains gated out of auto-renewal.
            if traffic_context is not None:
                await extend_subscription(db, target_sub, promocode.subscription_days, commit=False)
            else:
                await extend_subscription(db, target_sub, promocode.subscription_days)
                panel_result = await self._send_to_panel(
                    self.subscription_service.update_remnawave_user, db, target_sub
                )
                await self._refresh_after_panel_call(db, user, promocode, target_sub, panel_result)

            tariff_label = ''
            if settings.is_multi_tariff_enabled() and getattr(target_sub, 'tariff', None):
                tariff_label = f' «{target_sub.tariff.name}»'
            effects.append(
                f'⏰ Подписка{tariff_label} продлена на {format_days_declension(promocode.subscription_days)}'
            )
            logger.info(
                '✅ Подписка пользователя продлена на дней в RemnaWave',
                _format_user_log=self._format_user_log(user),
                subscription_days=promocode.subscription_days,
                subscription_id=target_sub.id,
            )

        # Трафик — часть набора бонусов, поэтому идёт рядом с днями и до
        # баланса: add_user_balance коммитит внутри себя, а всё, что трогает
        # подписку, может прерваться исключением с откатом активации.
        # Целевая подписка та же, что у дней, — второй раз не выбираем,
        # иначе в мультитарифе можно попасть в разные подписки одним кодом.
        traffic_gb = getattr(promocode, 'traffic_gb', 0) or 0
        traffic_skipped_unlimited = False
        if promocode.type == PromoCodeType.BALANCE_AND_DAYS.value and traffic_gb > 0:
            from app.database.crud.subscription import reactivate_subscription
            from app.services.traffic_purchase_service import add_subscription_traffic

            if target_sub is None:
                target_sub = await self._pick_target_subscription(db, user, promocode, subscription_id)

            if target_sub.traffic_limit_gb == 0:
                # Subscription.add_traffic на безлимите ничего не делает. Молча
                # дописать «пополнен на N ГБ» значит соврать: код сгорит, а
                # пользователь ничего не получит.
                traffic_skipped_unlimited = True
                logger.info(
                    'Трафик по промокоду не начислен: у подписки безлимит',
                    _format_user_log=self._format_user_log(user),
                    traffic_gb=traffic_gb,
                    subscription_id=target_sub.id,
                )
            else:
                if traffic_context is not None:
                    await add_subscription_traffic(db, target_sub, traffic_gb, panel=traffic_context[1], commit=False)
                    await reactivate_subscription(db, target_sub, commit=False)
                else:
                    await add_subscription_traffic(db, target_sub, traffic_gb)

                    # Трафик чаще всего дарят как раз тому, у кого он кончился, —
                    # такая подписка стоит в LIMITED. Без реактивации гигабайты
                    # лягут в базу, а update_remnawave_user отправит в панель тот же
                    # LIMITED, и доступ не вернётся. Тот же порядок, что во всех
                    # остальных начислениях трафика (handlers/subscription/traffic.py,
                    # handlers/admin/users.py, cabinet/routes/admin_users.py).
                    await reactivate_subscription(db, target_sub)
                    panel_result = await self._send_to_panel(
                        self.subscription_service.update_remnawave_user, db, target_sub
                    )
                    await self._refresh_after_panel_call(db, user, promocode, target_sub, panel_result)

                    # PATCH не всегда снимает LIMITED — включаем явно.
                    panel_user_id = (
                        target_sub.remnawave_id
                        if settings.is_multi_tariff_enabled() and target_sub.remnawave_id
                        else getattr(user, 'remnawave_id', None)
                    )
                    if panel_user_id and target_sub.status == SubscriptionStatus.ACTIVE.value:
                        await self.subscription_service.enable_remnawave_user(panel_user_id)

                effects.append(f'📦 Трафик пополнен на {traffic_gb} ГБ')
                logger.info(
                    '✅ Пользователю начислен трафик по промокоду',
                    _format_user_log=self._format_user_log(user),
                    traffic_gb=traffic_gb,
                    subscription_id=target_sub.id,
                )

        if (
            promocode.type in (PromoCodeType.BALANCE.value, PromoCodeType.BALANCE_AND_DAYS.value)
            and promocode.balance_bonus_kopeks > 0
        ):
            if traffic_context is not None:
                credited = await add_user_balance(
                    db,
                    user,
                    promocode.balance_bonus_kopeks,
                    f'Бонус по промокоду {promocode.code}',
                    create_transaction=False,
                    commit=False,
                )
                if not credited:
                    raise ValueError('balance_grant_failed')
                from app.database.crud.transaction import create_transaction
                from app.database.models import TransactionType

                transaction = await create_transaction(
                    db,
                    user_id=user.id,
                    type=TransactionType.DEPOSIT,
                    amount_kopeks=promocode.balance_bonus_kopeks,
                    description=f'Бонус по промокоду {promocode.code}',
                    commit=False,
                )
                if deferred_transactions is not None:
                    deferred_transactions.append(transaction)
            else:
                await add_user_balance(db, user, promocode.balance_bonus_kopeks, f'Бонус по промокоду {promocode.code}')

            effects.append(f'💰 Баланс пополнен на {settings.format_price(promocode.balance_bonus_kopeks)}')

        if promocode.type == PromoCodeType.TRIAL_SUBSCRIPTION.value:
            from app.database.crud.subscription import create_trial_subscription

            # Determine trial tariff — use promocode.tariff_id if set, else system default
            trial_tariff = None
            tariff_id_for_trial = None
            trial_traffic_limit = None
            trial_device_limit = None
            trial_squads: list[str] = []

            try:
                from app.database.crud.tariff import get_tariff_by_id as get_tariff, get_trial_tariff

                if promocode.tariff_id:
                    trial_tariff = await get_tariff(db, promocode.tariff_id)
                else:
                    trial_tariff = await get_trial_tariff(db)
                    if not trial_tariff:
                        trial_tariff_id = settings.get_trial_tariff_id()
                        if trial_tariff_id > 0:
                            trial_tariff = await get_tariff(db, trial_tariff_id)

                if trial_tariff:
                    from app.database.crud.server_squad import get_effective_tariff_squad_uuids

                    trial_traffic_limit = trial_tariff.traffic_limit_gb
                    trial_device_limit = trial_tariff.device_limit
                    tariff_id_for_trial = trial_tariff.id
                    trial_squads = await get_effective_tariff_squad_uuids(db, trial_tariff.allowed_squads)
            except Exception as e:
                logger.error('Ошибка получения тарифа для триального промокода', error=e)

            # Check if user already has a subscription with the same tariff
            existing_same_tariff_sub = None
            can_create_new = True
            if settings.is_multi_tariff_enabled():
                from app.database.crud.subscription import (
                    get_active_subscriptions_by_user_id,
                    get_all_subscriptions_by_user_id,
                )

                active_subs = await get_active_subscriptions_by_user_id(db, user.id)
                if tariff_id_for_trial:
                    existing_same_tariff_sub = next(
                        (s for s in active_subs if s.tariff_id == tariff_id_for_trial), None
                    )
                    if existing_same_tariff_sub is None:
                        # Revive an EXPIRED/DISABLED same-tariff subscription in place
                        # instead of inserting a duplicate row. The partial unique index
                        # uq_subscriptions_user_tariff_active only covers active/trial/
                        # limited, so a dup wouldn't error but would litter the table and
                        # break the one-sub-per-(user,tariff) invariant.
                        all_subs = await get_all_subscriptions_by_user_id(db, user.id)
                        existing_same_tariff_sub = next(
                            (
                                s
                                for s in all_subs
                                if s.tariff_id == tariff_id_for_trial
                                and s.status in (SubscriptionStatus.EXPIRED.value, SubscriptionStatus.DISABLED.value)
                            ),
                            None,
                        )
                else:
                    # No tariff configured — block if any subscription exists
                    can_create_new = len(active_subs) == 0
            else:
                existing_sub = await get_subscription_by_user_id(db, user.id)
                if existing_sub:
                    if tariff_id_for_trial and existing_sub.tariff_id == tariff_id_for_trial:
                        existing_same_tariff_sub = existing_sub
                    else:
                        can_create_new = False

            trial_days = (
                promocode.subscription_days if promocode.subscription_days > 0 else settings.TRIAL_DURATION_DAYS
            )
            # Override with tariff trial_duration_days if available
            tariff_trial_days = getattr(trial_tariff, 'trial_duration_days', None) if trial_tariff else None
            if tariff_trial_days and promocode.subscription_days <= 0:
                trial_days = tariff_trial_days

            if existing_same_tariff_sub:
                # User already has this tariff — extend it
                await extend_subscription(db, existing_same_tariff_sub, trial_days)
                panel_result = await self._send_to_panel(
                    self.subscription_service.update_remnawave_user, db, existing_same_tariff_sub
                )
                await self._refresh_after_panel_call(db, user, promocode, existing_same_tariff_sub, panel_result)

                effects.append(
                    f'⏰ Подписка «{trial_tariff.name if trial_tariff else ""}» продлена на {format_days_declension(trial_days)}'
                )
                logger.info(
                    '✅ Триал промокод: продлена существующая подписка',
                    _format_user_log=self._format_user_log(user),
                    trial_days=trial_days,
                    subscription_id=existing_same_tariff_sub.id,
                )
            elif can_create_new:
                if trial_device_limit is None and not settings.is_devices_selection_enabled():
                    trial_device_limit = settings.get_disabled_mode_device_limit()

                trial_subscription = await create_trial_subscription(
                    db,
                    user.id,
                    duration_days=trial_days,
                    traffic_limit_gb=trial_traffic_limit,
                    device_limit=trial_device_limit,
                    connected_squads=trial_squads or None,
                    tariff_id=tariff_id_for_trial,
                )

                remnawave_user = await self._send_to_panel(
                    self.subscription_service.create_remnawave_user, db, trial_subscription
                )
                await self._refresh_after_panel_call(
                    db, user, promocode, trial_subscription, remnawave_user, retry_update=False
                )
                if remnawave_user is None:
                    from app.database.crud.user import lock_user_for_pricing

                    # The trial row was committed before the panel call. Another
                    # purchase may already have converted it: cleanup must not
                    # delete paid access or a successfully bound panel account.
                    user = await lock_user_for_pricing(db, user.id)
                    await db.refresh(trial_subscription, with_for_update=True)
                    if not trial_subscription.is_trial:
                        raise ValueError('trial_provisioning_failed')
                    if trial_subscription.remnawave_id is None:
                        logger.error(
                            '❌ Триал промокод: не удалось создать пользователя в RemnaWave — откатываем подписку',
                            _format_user_log=self._format_user_log(user),
                            subscription_id=trial_subscription.id,
                            code=promocode.code,
                        )
                        await db.delete(trial_subscription)
                        raise ValueError('trial_provisioning_failed')

                    from app.services.remnawave_retry_queue import remnawave_retry_queue

                    remnawave_retry_queue.enqueue(
                        subscription_id=trial_subscription.id, user_id=user.id, action='update'
                    )

                effects.append(f'🎁 Активирована тестовая подписка на {format_days_declension(trial_days)}')
                logger.info(
                    '✅ Создана триал подписка для пользователя на дней',
                    _format_user_log=self._format_user_log(user),
                    trial_days=trial_days,
                    tariff_id=tariff_id_for_trial,
                )
            else:
                # No matching tariff to extend and a (different/existing) subscription
                # blocks creating a new trial. Raising (instead of appending an info line
                # and returning success) refunds the reserved use + claimed increment, so
                # the code is not silently burned and stays retryable.
                raise ValueError('trial_subscription_exists')

        if not effects and traffic_skipped_unlimited:
            # Трафик был единственной составляющей, а подписка безлимитная —
            # начислять нечего. Вернуть общий успех значит сжечь попытку: запись
            # использования и инкремент счётчика сделаны ДО эффектов и
            # откатываются только через исключение (тот же приём, что и у
            # trial_subscription_exists выше).
            raise ValueError('traffic_not_applicable')

        return '\n'.join(effects) if effects else '✅ Промокод активирован'

    async def deactivate_discount_promocode(
        self,
        db: AsyncSession,
        user_id: int,
        *,
        admin_initiated: bool = False,
    ) -> dict[str, Any]:
        """
        Деактивирует активный промокод на процентную скидку у пользователя.

        Действия:
        - Сбрасывает promo_offer_discount_percent / source / expires_at на пользователе
        - Удаляет запись PromoCodeUse (чтобы промокод мог быть повторно использован, если max_uses > current_uses)
        - Декрементирует current_uses на промокоде
        - Если промокод назначил промогруппу -- снимает её с пользователя

        Args:
            db: Сессия БД
            user_id: ID пользователя
            admin_initiated: True если деактивацию инициировал админ

        Returns:
            dict с ключами success, error (опционально), deactivated_code (опционально)
        """
        user: User | None = None
        try:
            user = await get_user_by_id(db, user_id)
            if not user:
                return {'success': False, 'error': 'user_not_found'}

            current_discount = getattr(user, 'promo_offer_discount_percent', 0) or 0
            source = getattr(user, 'promo_offer_discount_source', None)

            if current_discount <= 0 or not source or not source.startswith('promocode:'):
                return {'success': False, 'error': 'no_active_discount_promocode'}

            expires_at = getattr(user, 'promo_offer_discount_expires_at', None)
            # Если скидка уже истекла по времени -- тоже нечего деактивировать
            if expires_at is not None and expires_at <= datetime.now(UTC):
                # Просто зачистим протухшие данные
                user.promo_offer_discount_percent = 0
                user.promo_offer_discount_source = None
                user.promo_offer_discount_expires_at = None
                user.updated_at = datetime.now(UTC)
                await db.commit()
                return {'success': False, 'error': 'discount_already_expired'}

            promocode, promo_use = await get_active_discount_promocode_for_user(db, user_id)

            deactivated_code = source.split(':', 1)[1]

            # 1. Сбрасываем скидку на пользователе
            user.promo_offer_discount_percent = 0
            user.promo_offer_discount_source = None
            user.promo_offer_discount_expires_at = None
            user.updated_at = datetime.now(UTC)

            # 2. Откатываем использование промокода (если нашли запись)
            if promocode and promo_use:
                await db.delete(promo_use)
                if promocode.current_uses > 0:
                    promocode.current_uses -= 1
                    promocode.updated_at = datetime.now(UTC)

                # 3. Если промокод назначал промогруппу -- снимаем её
                if promocode.promo_group_id:
                    from app.database.crud.user_promo_group import (
                        has_user_promo_group,
                        remove_user_from_promo_group,
                    )

                    has_group = await has_user_promo_group(db, user_id, promocode.promo_group_id)
                    if has_group:
                        await remove_user_from_promo_group(db, user_id, promocode.promo_group_id, commit=False)
                        logger.info(
                            'Снята промогруппа ID у пользователя при деактивации промокода',
                            promo_group_id=promocode.promo_group_id,
                            _format_user_log=self._format_user_log(user),
                            deactivated_code=deactivated_code,
                        )

            await db.commit()

            initiator = 'администратором' if admin_initiated else 'пользователем'
            logger.info(
                'Промокод деактивирован',
                deactivated_code=deactivated_code,
                current_discount=current_discount,
                initiator=initiator,
                _format_user_log=self._format_user_log(user),
            )

            return {
                'success': True,
                'deactivated_code': deactivated_code,
                'discount_percent': current_discount,
            }

        except Exception as e:
            logger.error('Ошибка деактивации промокода для пользователя', user_id=user_id, error=e)
            await self._rollback_keeping_user_usable(db, user)
            return {'success': False, 'error': 'server_error'}
