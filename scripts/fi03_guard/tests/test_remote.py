from __future__ import annotations

# ruff: noqa: PT009, PT027 -- standalone unittest, no dependency on the sales bot test setup
import copy
import json
import socket
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts.fi03_guard import remote_worker as worker


class RemoteWorkerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.caddy = self.root / 'opt/remnanode/Caddyfile'
        self.caddy.parent.mkdir(parents=True)
        self.caddy.write_text(':80 { respond 204 }\n')
        self.original = self.caddy.read_text()
        self.payload = {
            'ip': '8.8.8.8',
            'domain': 'reserve.example.com',
            'action': 'preflight',
            'incident': 'abcdef0123456789',
            'old_ip': '1.1.1.1',
            'expected_hostname': 'fi03.test',
        }
        self.commands = []
        self.fail_validate = False

        def run(args, timeout=30, data=None):
            self.commands.append(args)
            if args == ['hostname']:
                return 'fi03.test\n'
            if args[:2] == ['ip', '-j']:
                return json.dumps([{'addr_info': [{'local': '8.8.8.8'}]}])
            if args[:2] == ['docker', 'inspect']:
                return json.dumps(
                    [
                        {'Mounts': [{'Destination': '/etc/letsencrypt', 'Source': '/etc/letsencrypt'}]},
                        {
                            'Mounts': [
                                {'Destination': '/etc/caddy/Caddyfile', 'Source': '/opt/remnanode/Caddyfile'},
                                {'Destination': '/var/www/html', 'Source': '/var/www/html'},
                            ]
                        },
                    ]
                )
            if args[0] == 'curl':
                return 'ip=8.8.8.8\n'
            if 'validate' in args and self.fail_validate:
                raise RuntimeError('invalid Caddyfile')
            if '--dump-config' in args:
                return json.dumps({'inbounds': [], 'outbounds': [{'tag': 'DIRECT', 'sendThrough': '1.1.1.1'}]})
            return ''

        def resolve(host, port, family):
            if family == socket.AF_INET6:
                raise socket.gaierror(socket.EAI_NONAME, 'no IPv6')
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, '', ('8.8.8.8', port))]

        for patcher in [
            patch.object(worker, 'run', side_effect=run),
            patch.object(worker.socket, 'getaddrinfo', side_effect=resolve),
            patch.object(worker, 'Path', side_effect=lambda p: self.root / str(p).lstrip('/')),
            patch.object(worker, 'check_certificate'),
        ]:
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_preflight_never_writes_or_restarts(self):
        self.assertTrue(worker.execute(self.payload)['ok'])
        self.assertEqual(self.caddy.read_text(), self.original)
        self.assertFalse(any('restart' in c or 'certbot' in c for c in self.commands))

    def test_wrong_machine_aborts(self):
        self.payload['expected_hostname'] = 'wrong-node'
        with self.assertRaises(RuntimeError):
            worker.execute(self.payload)
        self.assertEqual(self.caddy.read_text(), self.original)

    def test_unassigned_ip_aborts_before_any_change(self):
        self.payload['ip'] = '9.9.9.9'
        with self.assertRaises(RuntimeError):
            worker.execute(self.payload)
        self.assertFalse(any('certbot' in c for c in self.commands))

    def test_dns_mismatch_aborts(self):
        with patch.object(worker.socket, 'getaddrinfo', return_value=[(2, 1, 6, '', ('9.9.9.9', 443))]):
            with self.assertRaises(RuntimeError):
                worker.execute(self.payload)
        self.assertEqual(self.caddy.read_text(), self.original)

    def test_certificate_backups_preserve_inode_and_previous_sites(self):
        self.payload['action'] = 'certificate'
        inode = self.caddy.stat().st_ino
        result = worker.execute(self.payload)
        # Fake Path redirects the path to temp; result is already absolute under that temp root.
        backup = Path(result['backup'])
        self.assertEqual((backup / 'Caddyfile').read_text(), self.original)
        self.assertEqual(self.caddy.stat().st_ino, inode)
        self.assertIn(self.original, self.caddy.read_text())
        self.assertIn('http://reserve.example.com', self.caddy.read_text())
        self.assertEqual((backup / 'node-config.json').stat().st_mode & 0o777, 0o600)
        self.assertTrue(any(c[0] == 'certbot' and '--webroot' in c for c in self.commands))
        self.assertFalse(any(c[:3] == ['docker', 'restart', 'remnanode'] for c in self.commands))

    def test_validation_failure_restores_original_file(self):
        self.payload['action'] = 'certificate'
        self.fail_validate = True
        with self.assertRaises(RuntimeError):
            worker.execute(self.payload)
        self.assertEqual(self.caddy.read_text(), self.original)
        self.assertFalse(any(c[0] == 'certbot' for c in self.commands))

    def test_bad_domain_rejected(self):
        payload = copy.deepcopy(self.payload)
        payload['domain'] = 'bad\n} malicious'
        with self.assertRaises(RuntimeError):
            worker.execute(payload)
        self.assertEqual(self.commands, [])


if __name__ == '__main__':
    unittest.main()
