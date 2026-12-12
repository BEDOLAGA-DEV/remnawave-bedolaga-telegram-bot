"""Sent over strict-host-key SSH on stdin. Never installed or exposed as an HTTP endpoint.

Only the `certificate` action writes to the node, and the controller calls it after approval.
"""

from __future__ import annotations

import base64
import ipaddress
import json
import os
import re
import socket
import subprocess
import sys
from pathlib import Path


def run(args, timeout=30, data=None):
    # All callers below construct argv from fixed commands and validated fields; never use a shell.
    result = subprocess.run(args, input=data, capture_output=True, text=True, timeout=timeout, check=False)  # noqa: S603
    if result.returncode:
        # Command output can contain internal API tokens. Do not forward it to the controller/bot.
        raise RuntimeError(f'Command failed: {args[0]} (exit {result.returncode})')
    return result.stdout


def dump():
    raw = run(['docker', 'exec', 'remnanode', 'cli', '--dump-config'])
    raw = re.sub(r'\x1b\[[0-?]*[ -/]*[@-~]', '', raw)
    return json.JSONDecoder().raw_decode(raw[raw.index('{') :])[0]


def check_certificate(domain, container=False):
    path = f'/etc/letsencrypt/live/{domain}/fullchain.pem'
    pem = run(['docker', 'exec', 'remnanode', 'cat', path]) if container else Path(path).read_text()
    run(['openssl', 'x509', '-noout', '-checkhost', domain], data=pem)
    run(['openssl', 'x509', '-noout', '-checkend', '86400'], data=pem)
    if not container:
        public_cert = run(['openssl', 'x509', '-pubkey', '-noout'], data=pem)
        public_key = run(['openssl', 'pkey', '-in', f'/etc/letsencrypt/live/{domain}/privkey.pem', '-pubout'])
        if public_cert != public_key:
            raise RuntimeError('Certificate/private key mismatch')


def execute(payload):
    ip = str(ipaddress.IPv4Address(payload['ip']))
    domain = payload['domain']
    if not re.fullmatch(r'[a-z0-9.-]+', domain) or '..' in domain or '/' in domain:
        raise RuntimeError('Invalid domain')
    if run(['hostname']).strip() != payload['expected_hostname']:
        raise RuntimeError('Unexpected SSH destination hostname')
    addresses = json.loads(run(['ip', '-j', '-4', 'addr', 'show']))
    local = {a['local'] for link in addresses for a in link.get('addr_info', [])}
    if ip not in local:
        raise RuntimeError('Reserve IP is not assigned to this node; network configuration was not changed')
    resolved = {r[4][0] for r in socket.getaddrinfo(domain, 443, socket.AF_INET)}
    if resolved != {ip}:
        raise RuntimeError('Reserve domain A records do not match the approved IP')
    try:
        ipv6 = socket.getaddrinfo(domain, 443, socket.AF_INET6)
    except socket.gaierror as exc:
        if exc.errno not in (socket.EAI_NONAME, socket.EAI_NODATA):
            raise
        ipv6 = []
    if ipv6:
        raise RuntimeError('Reserve has AAAA records; IPv6 migration is not supported')
    inspect = json.loads(run(['docker', 'inspect', 'remnanode', 'caddy-remnawave']))
    mounts = [{m['Destination']: m['Source'] for m in container['Mounts']} for container in inspect]
    if mounts[0].get('/etc/letsencrypt') != '/etc/letsencrypt':
        raise RuntimeError('Unexpected certificate mount on remnanode')
    if (
        mounts[1].get('/etc/caddy/Caddyfile') != '/opt/remnanode/Caddyfile'
        or mounts[1].get('/var/www/html') != '/var/www/html'
    ):
        raise RuntimeError('Unexpected Caddy mounts')
    # HTTPS through the reserve source address must work before changing production.
    external = run(
        [
            'curl',
            '-4',
            '--noproxy',
            '*',
            '--interface',
            ip,
            '--connect-timeout',
            '5',
            '--max-time',
            '15',
            '-fsS',
            'https://1.1.1.1/cdn-cgi/trace',
        ],
        timeout=20,
    )
    if f'ip={ip}' not in external.splitlines():
        raise RuntimeError('Reserve egress IP verification failed')
    if payload['action'] == 'preflight':
        current = dump()
        direct = next(o for o in current['outbounds'] if o['tag'] == 'DIRECT')
        if direct.get('sendThrough') != payload['old_ip']:
            raise RuntimeError('Running node configuration differs from panel snapshot')
        return {'ok': True, 'action': 'preflight'}
    if payload['action'] == 'certificate':
        incident = payload['incident']
        if not re.fullmatch(r'[0-9a-f]{16}', incident):
            raise RuntimeError('Invalid incident')
        os.umask(0o077)
        backup = Path('/opt/remnanode') / f'fi03-guard-backup-{incident}'
        backup.mkdir(mode=0o700, exist_ok=False)
        path = Path('/opt/remnanode/Caddyfile')
        original = path.read_text()
        (backup / 'Caddyfile').write_text(original)
        (backup / 'node-config.json').write_text(json.dumps(dump()))
        if f'http://{domain} {{' not in original:
            # Keep existing domains for renewal; do not change the REALITY self-steal site.
            with path.open('w') as output:  # preserve inode of the bind-mounted file
                output.write(
                    original
                    + f"""\nhttp://{domain} {{
    bind 0.0.0.0
    handle /.well-known/acme-challenge/* {{
        root * /var/www/html
        file_server
    }}
    handle {{
        respond "OK" 200
    }}
}}
"""
                )
            try:
                run(
                    [
                        'docker',
                        'exec',
                        'caddy-remnawave',
                        'caddy',
                        'validate',
                        '--config',
                        '/etc/caddy/Caddyfile',
                        '--adapter',
                        'caddyfile',
                    ]
                )
                run(['docker', 'restart', 'caddy-remnawave'], timeout=60)
            except Exception:
                path.write_text(original)
                run(['docker', 'restart', 'caddy-remnawave'], timeout=60)
                raise
        challenge = Path('/var/www/html/.well-known/acme-challenge')
        challenge.mkdir(parents=True, exist_ok=True, mode=0o755)
        challenge.parent.chmod(0o755)
        challenge.chmod(0o755)
        run(
            [
                'certbot',
                'certonly',
                '--non-interactive',
                '--webroot',
                '-w',
                '/var/www/html',
                '--cert-name',
                domain,
                '-d',
                domain,
            ],
            timeout=240,
        )
        check_certificate(domain)
        check_certificate(domain, container=True)
        return {'ok': True, 'action': 'certificate', 'backup': str(backup)}
    if payload['action'] == 'verify':
        current = dump()
        matches = [i for i in current.get('inbounds', []) if i.get('tag') == 'HYSTERIA-FI03']
        if len(matches) != 1:
            raise RuntimeError('Runtime inbound missing')
        inbound = matches[0]
        certificates = inbound.get('streamSettings', {}).get('tlsSettings', {}).get('certificates', [])
        expected = {
            'certificateFile': f'/etc/letsencrypt/live/{domain}/fullchain.pem',
            'keyFile': f'/etc/letsencrypt/live/{domain}/privkey.pem',
        }
        if not any(all(c.get(k) == v for k, v in expected.items()) for c in certificates):
            raise RuntimeError('New certificate paths not applied on node')
        direct = next(o for o in current['outbounds'] if o['tag'] == 'DIRECT')
        if direct.get('sendThrough') != ip:
            raise RuntimeError('New sendThrough not applied on node')
        run(['ss', '-H', '-lun', 'sport', '=', ':443'])
        if not run(['ss', '-H', '-lun', 'sport', '=', ':443']).strip():
            raise RuntimeError('UDP 443 is not listening')
        check_certificate(domain, container=True)
        return {'ok': True, 'action': 'verify'}
    raise RuntimeError('Unknown action')


if __name__ == '__main__':
    try:
        result = execute(json.loads(base64.b64decode(sys.argv[1])))
        print(json.dumps(result))
    except Exception as exc:
        message = str(exc) if isinstance(exc, RuntimeError) else type(exc).__name__
        print(json.dumps({'ok': False, 'error': message}))
        sys.exit(1)
