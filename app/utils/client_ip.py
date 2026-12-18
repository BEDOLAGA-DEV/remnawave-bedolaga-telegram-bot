"""Разбор адреса клиента из заголовков прокси.

Прокси вроде nginx с ``$proxy_add_x_forwarded_for`` (и Cloudflare) не заменяют
``X-Forwarded-For``, а дописывают адрес своего peer в конец. Всё, что левее
последнего дописанного хопа, прислал сам клиент. Поэтому цепочку читаем справа
налево, пропуская доверенные прокси, и берём первый недоверенный адрес.
Нераспознанный хоп обрывает разбор: что стоит левее него, проверить нельзя.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from ipaddress import IPv4Address, IPv4Network, IPv6Address, IPv6Network, ip_address, ip_network


IPAddress = IPv4Address | IPv6Address
IPNetwork = IPv4Network | IPv6Network

# Опубликованные диапазоны Cloudflare (https://www.cloudflare.com/ips/). Адрес из них
# оказывается справа в X-Forwarded-For, только если соединение действительно пришло
# через Cloudflare, а Cloudflare дописывает адрес клиента левее себя.
CLOUDFLARE_TRUSTED_NETWORKS: tuple[IPNetwork, ...] = (
    ip_network('173.245.48.0/20'),
    ip_network('103.21.244.0/22'),
    ip_network('103.22.200.0/22'),
    ip_network('103.31.4.0/22'),
    ip_network('141.101.64.0/18'),
    ip_network('108.162.192.0/18'),
    ip_network('190.93.240.0/20'),
    ip_network('188.114.96.0/20'),
    ip_network('197.234.240.0/22'),
    ip_network('198.41.128.0/17'),
    ip_network('162.158.0.0/15'),
    ip_network('104.16.0.0/13'),
    ip_network('104.24.0.0/14'),
    ip_network('172.64.0.0/13'),
    ip_network('131.0.72.0/22'),
    ip_network('2400:cb00::/32'),
    ip_network('2606:4700::/32'),
    ip_network('2803:f800::/32'),
    ip_network('2405:b500::/32'),
    ip_network('2405:8100::/32'),
    ip_network('2a06:98c0::/29'),
    ip_network('2c0f:f248::/32'),
)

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


def is_cloudflare_ip(ip: IPAddress) -> bool:
    return any(ip in network for network in CLOUDFLARE_TRUSTED_NETWORKS)


def forwarded_for_hops(forwarded_for: str | None) -> list[IPAddress | None]:
    """Хопы ``X-Forwarded-For`` слева направо; на месте нераспознанного значения — ``None``."""
    return [parse_ip_candidate(part) for part in split_header_values(forwarded_for)]


def first_untrusted_hop(hops: Iterable[IPAddress | None], is_trusted: Callable[[IPAddress], bool]) -> IPAddress | None:
    """Первый справа хоп, который не является доверенным прокси.

    ``None``, если все хопы доверенные или разбор дошёл до нераспознанного значения:
    его дописал не стандартный прокси, и всё левее него мог выбрать сам клиент.
    """
    for hop in reversed(list(hops)):
        if hop is None:
            return None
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
