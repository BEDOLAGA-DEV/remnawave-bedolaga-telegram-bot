from __future__ import annotations

import base64
import copy
import json
import shlex
import socket
import subprocess
import tempfile
import time
from pathlib import Path

from .clients import GuardError
from .config import INBOUND, Config, Endpoint


class Remote:
    def __init__(self, cfg: Config):
        self.cfg = cfg

    def call(self, action: str, endpoint: Endpoint, incident: str, old_ip: str):
        ssh = self.cfg.raw['ssh']
        payload = base64.b64encode(
            json.dumps(
                {
                    'action': action,
                    'ip': endpoint.ip,
                    'domain': endpoint.domain,
                    'incident': incident,
                    'old_ip': old_ip,
                    'expected_hostname': ssh['expected_hostname'],
                }
            ).encode()
        ).decode()
        command = [
            '/usr/bin/ssh',
            '-T',
            '-o',
            'BatchMode=yes',
            '-o',
            'StrictHostKeyChecking=yes',
            '-o',
            'ConnectTimeout=10',
            '-o',
            'ServerAliveInterval=15',
            '-o',
            'ServerAliveCountMax=2',
            '-o',
            f'UserKnownHostsFile={ssh["known_hosts_file"]}',
            '-o',
            'IdentitiesOnly=yes',
            '-i',
            ssh['identity_file'],
            '-p',
            str(ssh.get('port', 22)),
            f'{ssh.get("user", "root")}@{ssh["host"]}',
            'python3 - ' + shlex.quote(payload),
        ]
        try:
            result = subprocess.run(  # noqa: S603 -- fixed executable, validated SSH fields, no shell
                command,
                input=Path(__file__).with_name('remote_worker.py').read_text(),
                text=True,
                capture_output=True,
                timeout=360,
                check=False,
            )
            data = json.loads(result.stdout)
        except (subprocess.SubprocessError, ValueError, OSError):
            raise GuardError(f'SSH {action}: нет подтверждённого результата; проверьте ноду') from None
        if result.returncode or data.get('ok') is not True:
            raise GuardError(f'SSH {action}: {data.get("error", "операция не подтверждена")}')
        return data


def switched_config(config: dict, endpoint: Endpoint) -> dict:
    result = copy.deepcopy(config)
    matches = [i for i in result['inbounds'] if i.get('tag') == INBOUND]
    if len(matches) != 1:
        raise GuardError('Не найден согласованный inbound')
    tls = matches[0]['streamSettings']['tlsSettings']
    certificates = tls.get('certificates', [])
    if len(certificates) != 1 or not certificates[0].get('certificateFile') or not certificates[0].get('keyFile'):
        raise GuardError('Ожидалась одна пара файлов сертификата; автоматическая замена запрещена')
    certificates[0]['certificateFile'] = f'/etc/letsencrypt/live/{endpoint.domain}/fullchain.pem'
    certificates[0]['keyFile'] = f'/etc/letsencrypt/live/{endpoint.domain}/privkey.pem'
    direct = [o for o in result['outbounds'] if o.get('tag') == 'DIRECT']
    if len(direct) != 1:
        raise GuardError('DIRECT должен быть единственным')
    direct[0]['sendThrough'] = endpoint.ip
    return result


def test_tunnel(cfg: Config, endpoint: Endpoint):
    """An isolated Xray client; never reuses the production bot or changes subscription templates."""
    with socket.socket() as listener:
        listener.bind(('127.0.0.1', 0))
        port = listener.getsockname()[1]
    config = {
        'log': {'loglevel': 'none'},
        'inbounds': [{'listen': '127.0.0.1', 'port': port, 'protocol': 'http', 'tag': 'test'}],
        'outbounds': [
            {
                'tag': 'proxy',
                'protocol': 'hysteria',
                'settings': {'address': endpoint.ip, 'port': 443, 'version': 2},
                'streamSettings': {
                    'network': 'hysteria',
                    'security': 'tls',
                    'hysteriaSettings': {'auth': cfg.test_auth, 'version': 2},
                    'tlsSettings': {'serverName': endpoint.domain, 'alpn': ['h3'], 'allowInsecure': False},
                    'finalmask': {'quicParams': {'congestion': 'bbr'}},
                },
            }
        ],
    }
    try:
        with tempfile.TemporaryDirectory(prefix='fi03-test-') as directory:
            path = Path(directory) / 'client.json'
            path.write_text(json.dumps(config))
            path.chmod(0o600)
            with subprocess.Popen(  # noqa: S603 -- configured trusted binary, private generated config
                [cfg.raw['xray_binary'], 'run', '-c', str(path)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
            ) as process:
                try:
                    deadline = time.monotonic() + 5
                    while True:
                        if process.poll() is not None:
                            raise GuardError('Тестовый Xray не запустился; проверьте версию ядра')
                        try:
                            with socket.create_connection(('127.0.0.1', port), timeout=0.2):
                                break
                        except OSError:
                            if time.monotonic() >= deadline:
                                raise GuardError('Тестовый HTTP-прокси не запустился') from None
                            time.sleep(0.1)
                    for url in ['https://api.ipify.org', 'https://1.1.1.1/cdn-cgi/trace']:
                        result = subprocess.run(  # noqa: S603 -- fixed curl, no shell, validated endpoint
                            [
                                '/usr/bin/curl',
                                '--noproxy',
                                '',
                                '--proxy',
                                f'http://127.0.0.1:{port}',
                                '--connect-timeout',
                                '5',
                                '--max-time',
                                '20',
                                '-fsS',
                                url,
                            ],
                            capture_output=True,
                            text=True,
                            timeout=25,
                            check=False,
                        )
                        if result.returncode == 0 and (
                            result.stdout.strip() == endpoint.ip or f'ip={endpoint.ip}' in result.stdout.splitlines()
                        ):
                            return
                    raise GuardError('Тест Hysteria не получил ожидаемый внешний IP')
                finally:
                    if process.poll() is None:
                        process.terminate()
                        try:
                            process.wait(timeout=5)
                        except subprocess.TimeoutExpired:
                            process.kill()
                            process.wait(timeout=5)
    except (OSError, subprocess.SubprocessError):
        raise GuardError('Не удалось выполнить тестовый Xray/curl') from None
