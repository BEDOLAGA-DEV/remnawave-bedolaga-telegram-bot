"""Shared IP extraction utilities for cabinet module."""

from __future__ import annotations

from functools import lru_cache
from ipaddress import IPv4Network, IPv6Network, ip_address, ip_network
from typing import Any

from fastapi import HTTPException, Request, status

from app.config import settings
from app.utils.client_ip import (
    IPAddress,
    first_untrusted_hop,
    forwarded_for_hops,
    is_cloudflare_ip,
    parse_ip_candidate,
)


@lru_cache(maxsize=16)
def _trusted_networks(trusted: frozenset[str]) -> tuple[IPv4Network | IPv6Network, ...]:
    networks: list[IPv4Network | IPv6Network] = []
    for entry in trusted:
        try:
            networks.append(ip_network(entry, strict=False))
        except ValueError:
            continue
    return tuple(networks)


def _address_is_trusted(addr: IPAddress, trusted: set[str]) -> bool:
    return any(addr in network for network in _trusted_networks(frozenset(trusted)))


def _is_trusted_hop(addr: IPAddress, trusted: set[str]) -> bool:
    """A hop inside the chain: a configured proxy or a Cloudflare edge in front of it."""
    return _address_is_trusted(addr, trusted) or is_cloudflare_ip(addr)


def _is_trusted_proxy(peer_ip: str, trusted: set[str]) -> bool:
    """Check if peer IP matches any trusted proxy entry (IP or CIDR)."""
    if not trusted:
        return False
    try:
        addr = ip_address(peer_ip)
    except ValueError:
        return False
    return _address_is_trusted(addr, trusted)


def _header_values(headers: Any, name: str) -> str:
    """All values of a header joined in order (several X-Forwarded-For lines form one chain)."""
    getlist = getattr(headers, 'getlist', None)
    if callable(getlist):
        return ','.join(value for value in getlist(name) if value)
    value = headers.get(name)
    return value or ''


def resolve_client_ip(peer_ip: str, headers: Any) -> str:
    """Client address for a request that arrived from ``peer_ip`` with ``headers``.

    Proxy headers are read only when the peer is listed in CABINET_TRUSTED_PROXIES.
    X-Forwarded-For is walked right to left, skipping trusted hops: proxies append
    the address they saw, so everything to the left of that is client-supplied.
    Cloudflare edges count as trusted hops: a Cloudflare address is appended only
    when the connection really came through Cloudflare, which puts the client to
    its left. An unparsable hop stops the walk and the peer is used.
    X-Real-IP is used only when there is no X-Forwarded-For at all.
    """
    trusted = settings.get_cabinet_trusted_proxies()
    if not trusted or not _is_trusted_proxy(peer_ip, trusted):
        return peer_ip

    forwarded_raw = _header_values(headers, 'x-forwarded-for')
    if forwarded_raw.strip():
        hops = forwarded_for_hops(forwarded_raw)
        if not hops:
            return peer_ip
        client = first_untrusted_hop(hops, lambda addr: _is_trusted_hop(addr, trusted))
        if client is not None:
            return str(client)
        if None in hops:
            # The walk stopped at a value no standard proxy appends; nothing to its left is verifiable.
            return peer_ip
        # Every hop is a trusted proxy: the leftmost one is the closest thing to a client.
        return str(hops[0])

    real_ip = parse_ip_candidate(headers.get('x-real-ip'))
    if real_ip is not None:
        return str(real_ip)

    return peer_ip


def get_client_ip(request: Request) -> str:
    """Extract real client IP, trusting proxy headers only from known proxies.

    Raises HTTPException 400 if the peer IP cannot be determined
    (request.client is None — e.g., test harness or broken transport).
    """
    if not request.client:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail='Unable to determine client IP',
        )
    return resolve_client_ip(request.client.host, request.headers)
