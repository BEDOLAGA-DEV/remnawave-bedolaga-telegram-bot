"""Permission Engine — RBAC + ABAC evaluation for admin cabinet.

Combines role-based permission checks (fnmatch wildcards) with
attribute-based access policies (time ranges, IP whitelists).
"""

from __future__ import annotations

import ipaddress
from datetime import UTC, datetime
from fnmatch import fnmatch
from typing import TYPE_CHECKING

import structlog
from sqlalchemy.ext.asyncio import AsyncSession

from app.database.crud.rbac import SUPERADMIN_LEVEL, AccessPolicyCRUD, AuditLogCRUD, UserRoleCRUD


if TYPE_CHECKING:
    from app.database.models import AccessPolicy, User


logger = structlog.get_logger(__name__)


def _is_legacy_admin(user: User) -> bool:
    """Check if user is a legacy config-based admin (ADMIN_IDS / ADMIN_EMAILS).

    Routed through is_user_admin_by_env so the ADMIN_EMAILS match honours the
    trusted email_verification_source guard. settings.is_admin() trusts
    email_verified alone, but untrusted sources (VK/Yandex OAuth) set
    email_verified=True without proof of ownership and must not escalate.
    """
    from app.services.rbac_bootstrap_service import is_user_admin_by_env

    return is_user_admin_by_env(user).is_admin


# ---------------------------------------------------------------------------
# Permission Registry — section -> available actions
# ---------------------------------------------------------------------------

PERMISSION_REGISTRY: dict[str, list[str]] = {
    'users': [
        'read',
        'edit',
        'block',
        'delete',
        'sync',
        'promo_group',
        'balance',
        'subscription',
        'send_offer',
        'send_message',
        'referral',
    ],
    'tickets': ['read', 'reply', 'close', 'settings'],
    'stats': ['read', 'export'],
    'sales_stats': ['read', 'export'],
    'broadcasts': ['read', 'create', 'edit', 'delete', 'send'],
    'tariffs': ['read', 'create', 'edit', 'delete'],
    'promocodes': ['read', 'create', 'edit', 'delete', 'stats'],
    'coupons': ['read', 'create', 'edit'],
    'promo_groups': ['read', 'create', 'edit', 'delete'],
    'promo_offers': ['read', 'create', 'edit', 'send'],
    'campaigns': ['read', 'create', 'edit', 'delete', 'stats'],
    'partners': ['read', 'edit', 'approve', 'revoke', 'settings'],
    'withdrawals': ['read', 'approve', 'reject'],
    'payments': ['read', 'edit', 'export'],
    'payment_methods': ['read', 'edit'],
    'servers': ['read', 'edit'],
    'remnawave': ['read', 'sync', 'manage'],
    'traffic': ['read', 'export'],
    'settings': ['read', 'edit'],
    'roles': ['read', 'create', 'edit', 'delete', 'assign'],
    'audit_log': ['read', 'export'],
    'system_errors': ['read', 'manage'],
    'channels': ['read', 'edit'],
    'ban_system': ['read', 'edit', 'ban', 'unban'],
    'reachability': ['read', 'run'],
    'dpichecker': ['read', 'run'],
    'wheel': ['read', 'edit'],
    'raffle': ['read', 'edit', 'draw', 'pii'],
    'apps': ['read', 'edit'],
    'email_templates': ['read', 'edit'],
    'pinned_messages': ['read', 'create', 'edit', 'delete'],
    'user_reminders': ['read', 'create', 'edit', 'delete'],
    'landings': ['read', 'create', 'edit', 'delete'],
    'updates': ['read', 'manage'],
    'bulk_actions': ['read', 'execute'],
    'info_pages': ['read', 'create', 'edit', 'delete'],
    'news': ['read', 'create', 'edit', 'delete'],
}


# ---------------------------------------------------------------------------
# Public helpers
# ---------------------------------------------------------------------------


def get_all_permissions() -> list[str]:
    """Return flat list of all permissions: ``['users:read', 'users:edit', ...]``."""
    return [f'{section}:{action}' for section, actions in PERMISSION_REGISTRY.items() for action in actions]


def permission_matches(user_perm: str, required_perm: str) -> bool:
    """Check if *user_perm* grants access for *required_perm*.

    Wildcard rules (fnmatch):
    - ``*:*``        matches everything
    - ``users:*``    matches ``users:read``, ``users:edit``, ...
    - ``users:read`` matches only ``users:read``
    """
    return fnmatch(required_perm, user_perm)


# ---------------------------------------------------------------------------
# Internal ABAC helpers
# ---------------------------------------------------------------------------


def _policy_matches_resource(policy: AccessPolicy, required_perm: str) -> bool:
    """Check if an ABAC policy applies to the requested permission.

    ``policy.resource`` is the section pattern (e.g. ``users`` or ``*``).
    ``policy.actions`` is a list of action patterns (e.g. ``['read', '*']``).
    """
    if ':' not in required_perm:
        return False

    section, action = required_perm.split(':', maxsplit=1)

    if not fnmatch(section, policy.resource):
        return False

    policy_actions: list[str] = policy.actions or []
    return any(fnmatch(action, pattern) for pattern in policy_actions)


SUPPORTED_CONDITION_KEYS: frozenset[str] = frozenset({'time_range', 'ip_whitelist', 'weekdays'})


def unknown_condition_keys(conditions: dict | None) -> set[str]:
    """Condition keys the engine does not evaluate (e.g. a rate limit it never enforced)."""
    if not conditions:
        return set()
    return {str(key) for key in conditions} - SUPPORTED_CONDITION_KEYS


def validate_policy_conditions(conditions: dict | None) -> None:
    """Reject conditions the engine cannot enforce, so a policy never silently means less than it says."""
    if not conditions:
        return
    unknown = unknown_condition_keys(conditions)
    if unknown:
        raise ValueError(f'Unsupported policy conditions: {", ".join(sorted(unknown))}')

    time_range = conditions.get('time_range')
    if time_range is not None:
        if not isinstance(time_range, dict):
            raise ValueError('time_range must be an object with start and end')
        try:
            datetime.strptime(str(time_range['start']), '%H:%M')
            datetime.strptime(str(time_range['end']), '%H:%M')
        except (KeyError, ValueError) as exc:
            raise ValueError('time_range start and end must be HH:MM') from exc

    ip_whitelist = conditions.get('ip_whitelist')
    if ip_whitelist is not None:
        if not isinstance(ip_whitelist, list) or not ip_whitelist:
            raise ValueError('ip_whitelist must be a non-empty list')
        for entry in ip_whitelist:
            try:
                ipaddress.ip_network(str(entry), strict=False)
            except ValueError as exc:
                raise ValueError(f'Invalid ip_whitelist entry: {entry}') from exc

    weekdays = conditions.get('weekdays')
    if weekdays is not None:
        if (
            not isinstance(weekdays, list)
            or not weekdays
            or not all(isinstance(day, int) and not isinstance(day, bool) and 0 <= day <= 7 for day in weekdays)
        ):
            raise ValueError('weekdays must be a non-empty list of day numbers 0-6 (0 = Sunday)')


def _evaluate_conditions(
    conditions: dict | None,
    *,
    ip_address: str | None = None,
) -> bool:
    """Evaluate ABAC conditions dict.  Returns ``True`` when ALL conditions are met.

    Supported keys:
    - ``time_range``: ``{"start": "09:00", "end": "18:00"}`` -- current UTC time
      must fall within the range (inclusive start, exclusive end).
    - ``ip_whitelist``: ``["192.168.1.0/24", "10.0.0.1"]`` -- *ip_address* must
      match at least one entry (CIDR network or exact host).
    - ``weekdays``: ``[1, 2, 3, 4, 5]`` -- current UTC day, 0 = Sunday ... 6 = Saturday
      (7 is accepted as Sunday too).

    Any other key is not evaluated; callers treat a policy carrying one as
    restrictive (see ``unknown_condition_keys``).
    """
    if not conditions:
        return True

    # --- weekdays ---
    weekdays = conditions.get('weekdays')
    if weekdays is not None:
        today = (datetime.now(UTC).weekday() + 1) % 7
        try:
            allowed_days = {int(day) % 7 for day in weekdays}
        except (TypeError, ValueError):
            logger.warning('Invalid weekdays condition', condition=weekdays)
            return False
        if today not in allowed_days:
            return False

    # --- time_range ---
    time_range = conditions.get('time_range')
    if time_range is not None:
        now = datetime.now(UTC).time()
        try:
            start = datetime.strptime(time_range['start'], '%H:%M').time()
            end = datetime.strptime(time_range['end'], '%H:%M').time()
        except (KeyError, ValueError) as exc:
            logger.warning('Invalid time_range condition', condition=time_range, error=str(exc))
            return False

        if start <= end:
            # Normal range, e.g. 09:00..18:00
            if not (start <= now < end):
                return False
        # Overnight range, e.g. 22:00..06:00
        elif not (now >= start or now < end):
            return False

    # --- ip_whitelist ---
    ip_whitelist: list[str] | None = conditions.get('ip_whitelist')
    if ip_whitelist is not None:
        if ip_address is None:
            # No IP provided but whitelist required -- deny
            return False

        try:
            client_ip = ipaddress.ip_address(ip_address)
        except ValueError:
            logger.warning('Invalid client IP address', ip_address=ip_address)
            return False

        matched = False
        for entry in ip_whitelist:
            try:
                network = ipaddress.ip_network(entry, strict=False)
                if client_ip in network:
                    matched = True
                    break
            except ValueError:
                logger.warning('Invalid IP whitelist entry', entry=entry)
                continue

        if not matched:
            return False

    return True


# ---------------------------------------------------------------------------
# Service class
# ---------------------------------------------------------------------------


class PermissionService:
    """Stateless permission engine combining RBAC + ABAC evaluation."""

    @staticmethod
    async def check_permission(
        db: AsyncSession,
        user: User,
        required_permission: str,
        *,
        ip_address: str | None = None,
    ) -> tuple[bool, str]:
        """Evaluate whether *user* may perform *required_permission*.

        Returns ``(allowed, reason)`` tuple.

        Algorithm:
        1. Aggregate user permissions via ``UserRoleCRUD.get_user_permissions``.
        2. Check if any RBAC permission matches the required one (fnmatch).
        3. If base RBAC permission is **not** granted -- deny immediately.
        4. Fetch ABAC policies applicable to the user's roles.
        5. Evaluate matching policies in priority order; **deny wins over allow**
           at the same priority level.
        """
        # Step 0 -- legacy config-based admins get full access
        if _is_legacy_admin(user):
            return True, 'Granted by legacy admin config'

        # Step 1 -- aggregate RBAC permissions
        permissions, role_names, max_level = await UserRoleCRUD.get_user_permissions(db, user.id)

        if not permissions:
            logger.debug(
                'Permission denied: no active roles',
                user_id=user.id,
                required=required_permission,
            )
            return False, 'No active roles assigned'

        # Step 2 -- RBAC wildcard matching
        rbac_granted = any(permission_matches(perm, required_permission) for perm in permissions)

        if not rbac_granted:
            logger.debug(
                'Permission denied: RBAC mismatch',
                user_id=user.id,
                required=required_permission,
                permissions=permissions,
            )
            return False, 'Permission not granted by any role'

        # Step 3 -- load ABAC policies for the user's roles
        user_roles = await UserRoleCRUD.get_user_roles(db, user.id)
        role_ids = [ur.role_id for ur in user_roles]
        policies = await AccessPolicyCRUD.get_policies_for_user(db, role_ids)

        if not policies:
            # No ABAC policies -- RBAC alone grants access
            return True, 'Granted by RBAC'

        # Step 4 -- evaluate ABAC policies (highest priority first, already sorted).
        # A deny policy applies when its conditions hold. An allow policy narrows the
        # RBAC grant: when allow policies match the permission, access needs at least
        # one of them with its conditions met ("only from these IPs", "only in office
        # hours"). A policy with conditions the engine cannot evaluate never widens
        # access: as a deny it applies, as an allow it is not satisfied.
        allow_policies = []
        satisfied_allow = False

        for policy in policies:
            if not _policy_matches_resource(policy, required_permission):
                continue

            unknown = unknown_condition_keys(policy.conditions)
            conditions_met = not unknown and _evaluate_conditions(policy.conditions, ip_address=ip_address)

            if policy.effect == 'deny':
                if conditions_met or unknown:
                    logger.debug(
                        'Permission denied by ABAC policy',
                        user_id=user.id,
                        required=required_permission,
                        policy_id=policy.id,
                        policy_name=policy.name,
                    )
                    return False, f'Denied by policy: {policy.name}'
                continue

            allow_policies.append(policy)
            if conditions_met:
                satisfied_allow = True

        if allow_policies and not satisfied_allow:
            names = ', '.join(policy.name for policy in allow_policies)
            logger.debug(
                'Permission denied: allow-policy conditions not met',
                user_id=user.id,
                required=required_permission,
                policies=names,
            )
            return False, f'Allowed only when policy conditions are met: {names}'

        return True, 'Granted by RBAC + ABAC'

    @staticmethod
    async def get_management_level(db: AsyncSession, user: User) -> int:
        """Effective level for managing roles, policies and staff.

        Superadmin-tier users (DB level 999 or env ADMIN_IDS/ADMIN_EMAILS) are promoted
        to ``SUPERADMIN_LEVEL + 1`` so they can manage peers at level 999.
        """
        _perms, _names, max_level = await UserRoleCRUD.get_user_permissions(db, user.id)
        if max_level >= SUPERADMIN_LEVEL:
            max_level = SUPERADMIN_LEVEL + 1
        if _is_legacy_admin(user):
            max_level = max(max_level, SUPERADMIN_LEVEL + 1)
        return max_level

    @staticmethod
    async def get_user_permissions(db: AsyncSession, user_id: int, user: User | None = None) -> dict:
        """Return aggregated permission info for a user.

        Returns::

            {
                'permissions': ['users:read', ...],
                'roles': ['editor', 'moderator'],
                'role_level': 50,
            }
        """
        permissions, role_names, max_level = await UserRoleCRUD.get_user_permissions(db, user_id)

        # Legacy config-based admins get full superadmin permissions
        # Level is SUPERADMIN_LEVEL + 1 so they can manage all roles including level-999
        if user is not None and not permissions and _is_legacy_admin(user):
            permissions = ['*:*']
            role_names = ['superadmin']
            max_level = SUPERADMIN_LEVEL + 1

        return {
            'permissions': permissions,
            'roles': role_names,
            'role_level': max_level,
        }

    @staticmethod
    async def log_action(
        db: AsyncSession,
        *,
        user_id: int,
        action: str,
        resource_type: str | None = None,
        resource_id: str | None = None,
        details: dict | None = None,
        ip_address: str | None = None,
        user_agent: str | None = None,
        status: str = 'success',
        request_method: str | None = None,
        request_path: str | None = None,
    ) -> None:
        """Persist an admin audit log entry via ``AuditLogCRUD``."""
        await AuditLogCRUD.create(
            db,
            user_id=user_id,
            action=action,
            resource_type=resource_type,
            resource_id=resource_id,
            details=details,
            ip_address=ip_address,
            user_agent=user_agent,
            status=status,
            request_method=request_method,
            request_path=request_path,
        )
