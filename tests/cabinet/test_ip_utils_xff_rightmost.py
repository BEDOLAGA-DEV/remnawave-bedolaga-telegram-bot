"""Client address behind a reverse proxy.

Proxies such as nginx with ``$proxy_add_x_forwarded_for`` append the address they
saw to whatever X-Forwarded-For the client sent. Only the hops added by trusted
proxies can be believed, so the chain is read right to left.
"""

from __future__ import annotations

import types

import pytest
from starlette.datastructures import Headers
from starlette.requests import Request

from app.cabinet import ip_utils
from app.cabinet.routes import support_ws
from app.config import settings
from app.external import yookassa_webhook
from app.utils.client_ip import rate_limit_ip_key
from tests.fixtures.memory_redis import memory_redis


PROXY = '172.18.0.5'
CLIENT = '203.0.113.7'
FREEKASSA_IP = '168.119.157.136'


def _request(peer: str, headers: dict[str, str] | list[tuple[str, str]] | None = None) -> Request:
    items = headers.items() if isinstance(headers, dict) else (headers or [])
    raw = [(name.lower().encode(), value.encode()) for name, value in items]
    return Request({'type': 'http', 'method': 'GET', 'headers': raw, 'client': (peer, 40000)})


@pytest.fixture
def trusted_docker_net(monkeypatch):
    monkeypatch.setattr(settings, 'CABINET_TRUSTED_PROXIES', '172.18.0.0/16')


@pytest.mark.parametrize('spoofed', ['1.1.1.1', '8.8.8.8', '9.9.9.9', 'garbage'])
def test_client_chosen_leftmost_forwarded_for_is_ignored(trusted_docker_net, spoofed):
    request = _request(PROXY, {'X-Forwarded-For': f'{spoofed}, {CLIENT}'})

    assert ip_utils.get_client_ip(request) == CLIENT


def test_trusted_hops_are_skipped_from_the_right(trusted_docker_net):
    request = _request(PROXY, {'X-Forwarded-For': f'1.1.1.1, {CLIENT}, 172.18.0.9'})

    assert ip_utils.get_client_ip(request) == CLIENT


def test_several_forwarded_for_lines_form_one_chain(trusted_docker_net):
    request = _request(PROXY, [('X-Forwarded-For', '1.1.1.1'), ('X-Forwarded-For', CLIENT)])

    assert ip_utils.get_client_ip(request) == CLIENT


def test_without_trusted_proxies_the_peer_is_used(monkeypatch):
    monkeypatch.setattr(settings, 'CABINET_TRUSTED_PROXIES', '')
    request = _request(PROXY, {'X-Forwarded-For': CLIENT, 'X-Real-IP': CLIENT})

    assert ip_utils.get_client_ip(request) == PROXY


def test_untrusted_peer_headers_are_ignored(trusted_docker_net):
    request = _request('93.184.216.34', {'X-Forwarded-For': CLIENT, 'X-Real-IP': CLIENT})

    assert ip_utils.get_client_ip(request) == '93.184.216.34'


def test_real_ip_header_is_used_only_without_forwarded_for(trusted_docker_net):
    assert ip_utils.get_client_ip(_request(PROXY, {'X-Real-IP': CLIENT})) == CLIENT

    both = _request(PROXY, {'X-Forwarded-For': CLIENT, 'X-Real-IP': '1.1.1.1'})
    assert ip_utils.get_client_ip(both) == CLIENT


def test_forwarded_for_of_only_trusted_hops_keeps_the_leftmost(trusted_docker_net):
    request = _request(PROXY, {'X-Forwarded-For': '172.18.0.30, 172.18.0.9'})

    assert ip_utils.get_client_ip(request) == '172.18.0.30'


CLOUDFLARE_EDGE = '172.64.1.1'


def test_clients_behind_cloudflare_keep_their_own_address(trusted_docker_net):
    # Cloudflare -> nginx ($proxy_add_x_forwarded_for) -> app: nginx appends the edge it saw.
    first = _request(PROXY, {'X-Forwarded-For': f'198.51.100.7, {CLOUDFLARE_EDGE}'})
    second = _request(PROXY, {'X-Forwarded-For': f'203.0.113.9, {CLOUDFLARE_EDGE}'})

    assert ip_utils.get_client_ip(first) == '198.51.100.7'
    assert ip_utils.get_client_ip(second) == '203.0.113.9'


def test_value_sent_to_cloudflare_by_the_client_is_ignored(trusted_docker_net):
    request = _request(PROXY, {'X-Forwarded-For': f'1.1.1.1, {CLIENT}, {CLOUDFLARE_EDGE}'})

    assert ip_utils.get_client_ip(request) == CLIENT


def test_cloudflare_address_claimed_by_a_direct_client_is_not_skipped(trusted_docker_net):
    # The client did not come through Cloudflare, so nginx appended its real address last.
    request = _request(PROXY, {'X-Forwarded-For': f'1.1.1.1, {CLOUDFLARE_EDGE}, {CLIENT}'})

    assert ip_utils.get_client_ip(request) == CLIENT


@pytest.mark.parametrize('token', ['unknown', '_hidden', 'garbage'])
def test_unparsable_hop_stops_the_walk_at_the_peer(trusted_docker_net, token):
    request = _request(PROXY, {'X-Forwarded-For': f'1.1.1.1, {token}'})

    assert ip_utils.get_client_ip(request) == PROXY


def test_unparsable_hop_after_trusted_hops_stops_the_walk(trusted_docker_net):
    request = _request(PROXY, {'X-Forwarded-For': '1.1.1.1, unknown, 172.18.0.9'})

    assert ip_utils.get_client_ip(request) == PROXY


def test_webhook_sender_behind_an_unparsable_hop_is_not_resolved():
    headers = Headers({'X-Forwarded-For': f'{FREEKASSA_IP}, unknown'})

    assert yookassa_webhook.resolve_webhook_sender_ip('127.0.0.1', headers) == ''


def test_ipv6_rate_limit_key_is_the_64_network():
    assert rate_limit_ip_key('2001:db8:1:2:aaaa::1') == '2001:db8:1:2::/64'
    assert rate_limit_ip_key('2001:db8:1:2:bbbb::9') == '2001:db8:1:2::/64'
    assert rate_limit_ip_key('2001:db8:1:3::1') != rate_limit_ip_key('2001:db8:1:2::1')
    assert rate_limit_ip_key('::ffff:203.0.113.7') == CLIENT
    assert rate_limit_ip_key(CLIENT) == CLIENT


@pytest.mark.asyncio
async def test_ip_rate_limit_counts_one_ipv6_subscriber_network_together(monkeypatch):
    from app.utils.cache import RateLimitCache

    with memory_redis(monkeypatch):
        for host in range(1, 4):
            limited = await RateLimitCache.is_ip_rate_limited(f'2001:db8:0:1::{host}', 'probe', limit=2, window=60)
        assert limited is True


def test_support_websocket_ignores_forwarded_for_from_a_public_peer(trusted_docker_net):
    websocket = types.SimpleNamespace(
        headers=Headers({'x-forwarded-for': '10.0.0.1'}),
        client=types.SimpleNamespace(host='93.184.216.34'),
    )

    assert support_ws._ws_client_ip(websocket) == '93.184.216.34'


def test_support_websocket_reads_the_chain_from_a_trusted_proxy(trusted_docker_net):
    websocket = types.SimpleNamespace(
        headers=Headers({'x-forwarded-for': f'10.0.0.1, {CLIENT}'}),
        client=types.SimpleNamespace(host=PROXY),
    )

    assert support_ws._ws_client_ip(websocket) == CLIENT


def test_freekassa_sender_is_not_taken_from_client_supplied_forwarded_for():
    headers = Headers({'X-Forwarded-For': f'{FREEKASSA_IP}, 93.184.216.34'})

    assert yookassa_webhook.resolve_webhook_sender_ip('127.0.0.1', headers) == '93.184.216.34'


def test_freekassa_sender_from_a_public_peer_ignores_headers():
    headers = Headers({'X-Forwarded-For': FREEKASSA_IP})

    assert yookassa_webhook.resolve_webhook_sender_ip('93.184.216.34', headers) == '93.184.216.34'


@pytest.mark.asyncio
async def test_freekassa_route_passes_the_resolved_sender(monkeypatch):
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient

    from app.webserver import payments

    seen: dict[str, str] = {}

    class _Service:
        async def process_freekassa_webhook(self, _db, **kwargs):
            seen['client_ip'] = kwargs['client_ip']
            return True

    async def _db_gen():
        yield object()

    monkeypatch.setattr(type(settings), 'is_freekassa_configured', lambda self: True)
    monkeypatch.setattr(payments, 'get_db', _db_gen)

    app = FastAPI()
    app.include_router(payments.create_payment_router(object(), _Service()))

    form = {
        'MERCHANT_ID': '1',
        'AMOUNT': '100',
        'MERCHANT_ORDER_ID': 'order-1',
        'SIGN': 'sig',
        'intid': '42',
    }
    transport = ASGITransport(app=app, client=('127.0.0.1', 40000))
    async with AsyncClient(transport=transport, base_url='http://bot') as client:
        response = await client.post(
            settings.FREEKASSA_WEBHOOK_PATH,
            data=form,
            headers={'X-Forwarded-For': f'{FREEKASSA_IP}, 93.184.216.34'},
        )

    assert response.status_code == 200, response.text
    assert seen['client_ip'] == '93.184.216.34'


async def _drive_aiohttp_freekassa_handler(monkeypatch, peer: str, headers: dict[str, str]) -> dict[str, str]:
    from unittest.mock import MagicMock

    from aiohttp.test_utils import make_mocked_request
    from multidict import MultiDict

    from app.database import database
    from app.external.webhook_server import WebhookServer
    from app.services import payment_service

    seen: dict[str, str] = {}

    class _Service:
        def __init__(self, _bot):
            pass

        async def process_freekassa_webhook(self, db, **kwargs):
            seen['client_ip'] = kwargs['client_ip']
            return True

    class _Session:
        async def __aenter__(self):
            return object()

        async def __aexit__(self, *_exc):
            return False

    monkeypatch.setattr(payment_service, 'PaymentService', _Service)
    monkeypatch.setattr(database, 'AsyncSessionLocal', _Session)

    transport = MagicMock()
    transport.get_extra_info.side_effect = lambda name, default=None: (peer, 40000) if name == 'peername' else default
    request = make_mocked_request('POST', settings.FREEKASSA_WEBHOOK_PATH, headers=headers, transport=transport)
    form = MultiDict(
        {'MERCHANT_ID': '1', 'AMOUNT': '100', 'MERCHANT_ORDER_ID': 'order-1', 'SIGN': 'sig', 'intid': '42'}
    )

    async def _post():
        return form

    monkeypatch.setattr(request, 'post', _post)

    server = WebhookServer.__new__(WebhookServer)
    server.bot = None
    response = await server._freekassa_webhook_handler(request)

    assert response.status == 200, response.text
    return seen


@pytest.mark.asyncio
async def test_aiohttp_freekassa_handler_ignores_forwarded_for_from_a_public_peer(monkeypatch):
    seen = await _drive_aiohttp_freekassa_handler(monkeypatch, '93.184.216.34', {'X-Forwarded-For': FREEKASSA_IP})

    assert seen['client_ip'] == '93.184.216.34'


@pytest.mark.asyncio
async def test_aiohttp_freekassa_handler_reads_the_chain_from_the_right(monkeypatch):
    seen = await _drive_aiohttp_freekassa_handler(
        monkeypatch, '127.0.0.1', {'X-Forwarded-For': f'{FREEKASSA_IP}, 93.184.216.34'}
    )

    assert seen['client_ip'] == '93.184.216.34'


def test_docker_without_trusted_proxies_warns_at_startup(monkeypatch):
    monkeypatch.setenv('DOCKER_ENV', 'true')
    monkeypatch.setattr(settings, 'CABINET_TRUSTED_PROXIES', '')
    monkeypatch.setattr(settings, 'CABINET_ENABLED', True)

    warnings = settings.collect_insecure_default_warnings()

    assert any('CABINET_TRUSTED_PROXIES' in message for message in warnings)

    monkeypatch.setattr(settings, 'CABINET_TRUSTED_PROXIES', '172.18.0.0/16')
    assert not any('CABINET_TRUSTED_PROXIES' in message for message in settings.collect_insecure_default_warnings())


def test_trusted_proxies_key_is_documented_commented_in_env_example():
    from pathlib import Path

    lines = (Path(__file__).resolve().parents[2] / '.env.example').read_text('utf-8').splitlines()

    assert '#CABINET_TRUSTED_PROXIES=' in lines
    assert not any(line.startswith('CABINET_TRUSTED_PROXIES') for line in lines)
