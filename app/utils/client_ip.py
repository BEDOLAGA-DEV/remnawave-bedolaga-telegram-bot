"""Разбор адреса клиента из заголовков прокси.

Прокси вроде nginx с ``$proxy_add_x_forwarded_for`` (и Cloudflare) не заменяют
``X-Forwarded-For``, а дописывают адрес своего peer в конец. Всё, что левее
последнего дописанного хопа, прислал сам клиент. Поэтому цепочку читаем справа
налево, пропуская доверенные прокси, и берём первый недоверенный адрес.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from ipaddress import IPv4Address, IPv6Address, IPv6Network, ip_address


IPAddress = IPv4Address | IPv6Address

# Провайдер обычно выдаёт абоненту целую /64: внутри неё адрес меняется бесплатно,
# поэтому лимиты по IPv6 считаем на сеть, а не на отдельный адрес.
IPV6_RATE_LIMIT_PREFIX = 64


def parse_ip_candidate(candidate: str | None) -> IPAddress | None:
    """Адрес из значения заголовка: допускает ``[v6]:port``, ``v4:port`` и zone id."""
    if not candidate:
        return None
    value = candidate.strip()
    if not value:
        return None

    if value.startswith('[') and ']' in value:
        value = value[1 : value.index(']')]

    if '%' in value:
        value = value.split('%', 1)[0]

    if value.count(':') == 1 and '.' in value:
        host, _, port = value.rpartition(':')
        if port.isdigit():
            value = host

    try:
        return ip_address(value)
    except ValueError:
        return None


def split_header_values(*values: str | None) -> list[str]:
    """Элементы списочных заголовков (``a, b, c``) в исходном порядке, без пустых."""
    parts: list[str] = []
    for value in values:
        if not value:
            continue
        for part in value.split(','):
            normalized = part.strip()
            if normalized:
                parts.append(normalized)
    return parts


def forwarded_for_hops(forwarded_for: str | None) -> list[IPAddress]:
    """Разобранные хопы ``X-Forwarded-For`` слева направо; мусорные значения отброшены."""
    hops: list[IPAddress] = []
    for part in split_header_values(forwarded_for):
        parsed = parse_ip_candidate(part)
        if parsed is not None:
            hops.append(parsed)
    return hops


def first_untrusted_hop(hops: Iterable[IPAddress], is_trusted: Callable[[IPAddress], bool]) -> IPAddress | None:
    """Первый справа хоп, который не является доверенным прокси."""
    for hop in reversed(list(hops)):
        if not is_trusted(hop):
            return hop
    return None


def rate_limit_ip_key(ip: str) -> str:
    """Ключ лимита для адреса: IPv4 как есть, IPv6 — его /64.

    IPv4-mapped IPv6 (``::ffff:1.2.3.4``) сводится к IPv4. Нераспознанная строка
    возвращается без изменений, чтобы лимит не пропадал.
    """
    parsed = parse_ip_candidate(ip)
    if parsed is None:
        return ip
    if isinstance(parsed, IPv6Address):
        if parsed.ipv4_mapped is not None:
            return str(parsed.ipv4_mapped)
        network = IPv6Network((parsed, IPV6_RATE_LIMIT_PREFIX), strict=False)
        return str(network)
    return str(parsed)
