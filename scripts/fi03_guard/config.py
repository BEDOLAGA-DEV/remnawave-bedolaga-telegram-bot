from __future__ import annotations

import ipaddress
import json
import os
import re
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit


NODE_UUID = '4a5556f2-3148-4ba0-b3d7-2a913a75b0dc'
HOST_UUID = 'd879aab0-7ae5-41b3-a6b7-2ee3519a2335'
PROFILE_UUID = 'f081ede9-ba87-4bbc-b2d1-b25591044534'
INBOUND = 'HYSTERIA-FI03'


def domain_name(value: str) -> str:
    value = value.lower().rstrip('.')
    if (
        len(value) > 253
        or '.' not in value
        or not all(re.fullmatch(r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?', label) for label in value.split('.'))
    ):
        raise ValueError('Invalid reserve domain')
    return value


@dataclass(frozen=True)
class Endpoint:
    ip: str
    domain: str

    @classmethod
    def parse(cls, raw: dict) -> Endpoint:
        ip = ipaddress.ip_address(raw['ip'])
        if ip.version != 4 or not ip.is_global:
            raise ValueError('Reserve must use a public IPv4 address')
        return cls(str(ip), domain_name(raw['domain']))


@dataclass
class Config:
    raw: dict
    panel_token: str
    telegram_token: str
    chebur_token: str
    test_auth: str
    admins: frozenset[int]
    chat_id: int

    @classmethod
    def load(cls, path: Path) -> Config:
        raw = json.loads(path.read_text())
        required = [
            'PANEL_API_TOKEN',
            'TELEGRAM_BOT_TOKEN',
            'CHEBURCHECK_API_TOKEN',
            'FI03_TEST_AUTH',
            'TELEGRAM_ADMIN_IDS',
            'TELEGRAM_CHAT_ID',
        ]
        if any(not os.environ.get(key) for key in required):
            raise ValueError('Required environment variables are missing; see .env.example')
        result = cls(
            raw,
            os.environ['PANEL_API_TOKEN'],
            os.environ['TELEGRAM_BOT_TOKEN'],
            os.environ['CHEBURCHECK_API_TOKEN'],
            os.environ['FI03_TEST_AUTH'],
            frozenset(int(x.strip()) for x in os.environ['TELEGRAM_ADMIN_IDS'].split(',')),
            int(os.environ['TELEGRAM_CHAT_ID']),
        )
        for key in ('panel_url', 'prometheus_url'):
            url = urlsplit(raw[key])
            if url.username or url.password or url.query or url.fragment or url.scheme not in ('https', 'http'):
                raise ValueError(f'Invalid {key}')
            if url.scheme == 'http' and url.hostname not in ('localhost', '127.0.0.1', '::1'):
                try:
                    private_prometheus = key == 'prometheus_url' and ipaddress.ip_address(url.hostname).is_private
                except ValueError:
                    private_prometheus = False
                if not private_prometheus:
                    raise ValueError(f'{key}: HTTP allowed only on loopback or a private Prometheus IP')
        if raw.get('mode', 'observe') not in ('observe', 'armed'):
            raise ValueError('mode must be observe or armed')
        if raw.get('node_uuid', NODE_UUID) != NODE_UUID or raw.get('host_uuid', HOST_UUID) != HOST_UUID:
            raise ValueError('This service is restricted to the agreed FI_03 node and host')
        if raw.get('profile_uuid', PROFILE_UUID) != PROFILE_UUID:
            raise ValueError('Unexpected FI_03 profile UUID')
        if not 0 < result.number('drop_ratio', 0.5) < 1:
            raise ValueError('Invalid drop ratio')
        for key, default in [
            ('poll_seconds', 30),
            ('window_seconds', 300),
            ('approval_seconds', 600),
            ('minimum_baseline', 20),
            ('minimum_fresh_probes', 5),
            ('minimum_operators', 2),
            ('cooldown_seconds', 3600),
            ('chebur_interval_seconds', 900),
        ]:
            if result.number(key, default) <= 0:
                raise ValueError(f'{key} must be positive')
        if not 0.5 <= result.number('blocked_ratio', 0.5) <= 1:
            raise ValueError('blocked_ratio must be >= 0.5')
        ssh = raw['ssh']
        if not re.fullmatch(r'[a-zA-Z0-9.-]+', ssh['host']) or ssh['host'].startswith('-'):
            raise ValueError('SSH host must be a literal hostname/IP')
        if not re.fullmatch(r'[a-z_][a-z0-9_-]*', ssh.get('user', 'root')):
            raise ValueError('Invalid SSH user')
        if not 1 <= int(ssh.get('port', 22)) <= 65535:
            raise ValueError('Invalid SSH port')
        for key in ('identity_file', 'known_hosts_file'):
            if not Path(ssh[key]).is_absolute():
                raise ValueError('SSH files must use absolute paths')
        if not Path(raw['xray_binary']).is_absolute():
            raise ValueError('xray_binary must be absolute')
        result.reserves()
        return result

    def number(self, key: str, default: float) -> float:
        return float(self.raw.get(key, default))

    def reserves(self) -> list[Endpoint]:
        endpoints = [Endpoint.parse(x) for x in json.loads(Path(self.raw['reserve_file']).read_text())]
        if len({x.ip for x in endpoints}) != len(endpoints) or len({x.domain for x in endpoints}) != len(endpoints):
            raise ValueError('Reserve IPs and domains must be unique')
        return endpoints
