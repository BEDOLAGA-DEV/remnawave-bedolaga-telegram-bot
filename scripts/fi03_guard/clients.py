from __future__ import annotations

import hashlib
import ipaddress
import json
import time
from dataclasses import dataclass
from urllib.parse import quote

import httpx

from .config import HOST_UUID, INBOUND, NODE_UUID, PROFILE_UUID, Config


class GuardError(Exception):
    """Messages are deliberately safe for Telegram/journald: never include HTTP bodies or credentials."""


def http_json(client: httpx.Client, method: str, url: str, **kwargs):
    try:
        response = client.request(method, url, **kwargs)
        response.raise_for_status()
        return response.json()
    except httpx.HTTPStatusError as exc:
        raise GuardError(f'HTTP {exc.response.status_code}; операция {method} не подтверждена') from None
    except (httpx.HTTPError, ValueError):
        raise GuardError(f'Ошибка сети/JSON при {method}; результат операции неизвестен') from None


def parse_sse(lines):
    event, data = 'message', []
    for line in lines:
        if not line:
            if data:
                yield event, json.loads('\n'.join(data))
            event, data = 'message', []
        elif line.startswith('event:'):
            event = line[6:].strip()
        elif line.startswith('data:'):
            data.append(line[5:].lstrip())


@dataclass
class Verdict:
    blocked: bool
    fresh: int
    blocked_count: int
    operators: int
    cached: int
    complete: bool
    manual_required: bool = False
    list_blocked: bool | None = None

    def summary(self) -> str:
        if self.manual_required:
            listed = {True: 'найден в списках', False: 'не найден в списках', None: 'нет данных'}[self.list_blocked]
            return (
                f'Чебурчек: {listed}. Сканеры не запускались: API-ключ не задан. '
                'Доступность из РФ и ТСПУ-блокировка автоматически не подтверждены.'
            )
        return (
            f'Чебурчек: блокировка у {self.blocked_count}/{self.fresh} свежих сканеров, '
            f'операторов с блокировкой: {self.operators}; кеш: {self.cached}; '
            f'поток завершён: {self.complete}'
        )


def probe_verdict(results: list[dict], complete: bool, cfg: Config) -> Verdict:
    # Deduplicate by probe_id. Missing cached=false must never authorize a migration.
    unique = {str(r['probe_id']): r for r in results if r.get('probe_id') is not None}
    fresh = [r for r in unique.values() if r.get('cached') is False]
    blocked = [r for r in fresh if set(r.get('verdicts', [])) & {'tspu_block', 'sni_block'}]
    operators = {str(r.get('asn') or r.get('provider')) for r in blocked if r.get('asn') or r.get('provider')}
    confirmed = (
        complete
        and len(fresh) >= cfg.number('minimum_fresh_probes', 5)
        and len(blocked) / max(1, len(fresh)) >= cfg.number('blocked_ratio', 0.5)
        and len(operators) >= cfg.number('minimum_operators', 2)
    )
    return Verdict(
        confirmed,
        len(fresh),
        len(blocked),
        len(operators),
        sum(r.get('cached') is not False for r in unique.values()),
        complete,
    )


class Cheburcheck:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.client = httpx.Client(timeout=httpx.Timeout(30, connect=10), trust_env=False)

    def check(self, ip: str) -> Verdict:
        ipaddress.IPv4Address(ip)
        base = 'https://cheburcheck.ru/api/v1'
        data = http_json(self.client, 'GET', base + '/check', params={'target': ip})
        if not self.cfg.chebur_token:
            listed = data.get('blocked')
            return Verdict(
                False,
                0,
                0,
                0,
                0,
                False,
                manual_required=True,
                list_blocked=listed if isinstance(listed, bool) else None,
            )
        context = data.get('id')
        if not isinstance(context, str) or not context:
            raise GuardError('Чебурчек не выдал контекст сетевой проверки')
        results, complete = [], False
        start = time.monotonic()
        try:
            with self.client.stream(
                'GET',
                base + '/probe/' + quote(context, safe=''),
                headers={'Authorization': f'Bearer {self.cfg.chebur_token}'},
            ) as response:
                response.raise_for_status()
                for event, payload in parse_sse(response.iter_lines()):
                    if time.monotonic() - start > 180:
                        break
                    if event == 'result':
                        results.append(payload)
                    elif event == 'done':
                        complete = True
                        break
        except (httpx.HTTPError, ValueError, TypeError):
            raise GuardError('Сетевые сканеры Чебурчека не завершили проверку') from None
        return probe_verdict(results, complete, self.cfg)


class Panel:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.client = httpx.Client(
            base_url=cfg.raw['panel_url'].rstrip('/') + '/',
            headers={'Authorization': f'Bearer {cfg.panel_token}'},
            timeout=30,
            trust_env=False,
        )
        self.prometheus = httpx.Client(timeout=15, trust_env=False)

    def api(self, method, path, body=None):
        data = http_json(self.client, method, path.lstrip('/'), **({'json': body} if body is not None else {}))
        if 'response' not in data:
            raise GuardError('Панель вернула неизвестную структуру ответа')
        return data['response']

    def snapshot(self) -> dict:
        node = self.api('GET', f'nodes/{NODE_UUID}')
        host = self.api('GET', f'hosts/{HOST_UUID}')
        profile = self.api('GET', f'config-profiles/{PROFILE_UUID}')
        active = node.get('configProfile', {}).get('activeConfigProfileUuid')
        if active != PROFILE_UUID or host.get('inbound', {}).get('configProfileUuid') != PROFILE_UUID:
            raise GuardError('Нода/хост больше не используют согласованный профиль FI_03')
        matches = [i for i in profile['config'].get('inbounds', []) if i.get('tag') == INBOUND]
        if len(matches) != 1 or matches[0].get('protocol') != 'hysteria' or matches[0].get('port') != 443:
            raise GuardError('Ожидался единственный HYSTERIA-FI03 на порту 443')
        if host.get('port') != 443 or node.get('isDisabled') or not node.get('isConnected'):
            raise GuardError('Нода отключена/недоступна либо порт хоста не 443; перенос остановлен')
        if host.get('isDisabled'):
            raise GuardError('Основной хост FI_03 отключён администратором; сервис его не включает')
        if host.get('keepSniBlank') or host.get('overrideSniFromAddress'):
            raise GuardError('У хоста включено переопределение SNI; требуется ручная проверка')
        # Updating a shared profile would restart/change other nodes: prohibit it.
        peers = self.api('GET', 'nodes')
        for peer in peers:
            if (
                peer.get('uuid') != NODE_UUID
                and not peer.get('isDisabled')
                and peer.get('configProfile', {}).get('activeConfigProfileUuid') == PROFILE_UUID
            ):
                raise GuardError('Профиль используется другой включённой нодой; перенос запрещён')
        config = profile['config']
        direct = [o for o in config.get('outbounds', []) if o.get('tag') == 'DIRECT']
        if len(direct) != 1 or direct[0].get('protocol') != 'freedom':
            raise GuardError('Не найден единственный DIRECT/freedom')
        ip = str(ipaddress.IPv4Address(direct[0]['sendThrough']))
        return {'node': node, 'host': host, 'profile': profile, 'ip': ip}

    def online(self) -> int:
        # timestamp(metric) yields the original scrape timestamp, unlike the query evaluation time.
        metric = f'remnawave_node_online_users{{job="remnawave",node_uuid="{NODE_UUID}"}}'
        base = self.cfg.raw['prometheus_url'].rstrip('/') + '/api/v1/query'
        values = []
        for expression in [metric, f'timestamp({metric})']:
            data = http_json(self.prometheus, 'GET', base, params={'query': expression})
            rows = data.get('data', {}).get('result', [])
            if data.get('status') != 'success' or len(rows) != 1:
                raise GuardError('Prometheus: нужна ровно одна метрика FI_03; нет данных или дубли scrape')
            values.append(float(rows[0]['value'][1]))
        if not 0 <= time.time() - values[1] <= self.cfg.number('max_metric_age_seconds', 90):
            raise GuardError('Метрика FI_03 устарела или часы рассинхронизированы')
        if values[0] < 0 or not values[0].is_integer():
            raise GuardError('Некорректный онлайн FI_03')
        return int(values[0])

    def patch_profile(self, config):
        return self.api('PATCH', 'config-profiles', {'uuid': PROFILE_UUID, 'config': config})

    def patch_host(self, fields):
        return self.api('PATCH', 'hosts', {'uuid': HOST_UUID, **fields})


def fingerprint(snapshot: dict) -> str:
    host = snapshot['host']
    relevant = {
        'config': snapshot['profile']['config'],
        'node': {key: snapshot['node'].get(key) for key in ['address', 'port', 'configProfile', 'isDisabled']},
        'host': host,
    }
    return hashlib.sha256(json.dumps(relevant, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


class Telegram:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.client = httpx.Client(timeout=45, trust_env=False)
        self.base = f'https://api.telegram.org/bot{cfg.telegram_token}/'

    def call(self, method: str, **payload):
        data = http_json(self.client, 'POST', self.base + method, json=payload)
        if not data.get('ok'):
            raise GuardError('Telegram API отклонил запрос')
        return data['result']

    def send(self, text: str, incident: str | None = None):
        payload = {'chat_id': self.cfg.chat_id, 'text': text[:4000]}
        if incident:
            payload['reply_markup'] = {
                'inline_keyboard': [
                    [
                        {'text': 'Разрешить перенос', 'callback_data': f'yes:{incident}'},
                        {'text': 'Отклонить', 'callback_data': f'no:{incident}'},
                    ]
                ]
            }
        return self.call('sendMessage', **payload)
