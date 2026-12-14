from __future__ import annotations

# Standalone unittest suite deliberately runs without the sales bot's pytest/conftest dependencies.
# ruff: noqa: PT009, PT027
import copy
import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import httpx

from scripts.fi03_guard.clients import (
    Cheburcheck,
    GuardError,
    Panel,
    Verdict,
    fingerprint,
    http_json,
    parse_sse,
    probe_verdict,
)
from scripts.fi03_guard.config import HOST_UUID, INBOUND, NODE_UUID, PROFILE_UUID, Config, Endpoint
from scripts.fi03_guard.remote import switched_config
from scripts.fi03_guard.service import Service, sudden_drop
from scripts.fi03_guard.state import State


class GuardTestCase(unittest.TestCase):
    def make_state(self, directory):
        state = State(directory)
        self.addCleanup(state.close)
        return state


def cfg(mode='armed'):
    return Config(
        {'mode': mode, 'panel_url': 'http://127.0.0.1:3000/api', 'prometheus_url': 'http://127.0.0.1:9090', 'ssh': {}},
        'panel-secret',
        'telegram-secret',
        'chebur-secret',
        'test-auth',
        frozenset({123}),
        -1001,
    )


def snapshot():
    return {
        'node': {
            'uuid': NODE_UUID,
            'address': '177.3.214.142',
            'port': 2222,
            'isConnected': True,
            'isDisabled': False,
            'configProfile': {'activeConfigProfileUuid': PROFILE_UUID},
        },
        'host': {
            'uuid': HOST_UUID,
            'address': 'fast.supergpt.my',
            'port': 443,
            'sni': 'fast.supergpt.my',
            'isDisabled': False,
            'isHidden': False,
            'inbound': {'configProfileUuid': PROFILE_UUID},
        },
        'profile': {
            'uuid': PROFILE_UUID,
            'config': {
                'inbounds': [
                    {
                        'tag': INBOUND,
                        'protocol': 'hysteria',
                        'port': 443,
                        'settings': {'clients': []},
                        'streamSettings': {
                            'security': 'tls',
                            'tlsSettings': {
                                'certificates': [
                                    {
                                        'certificateFile': '/etc/letsencrypt/live/fast.supergpt.my/fullchain.pem',
                                        'keyFile': '/etc/letsencrypt/live/fast.supergpt.my/privkey.pem',
                                    }
                                ]
                            },
                        },
                    }
                ],
                'outbounds': [
                    {'tag': 'DIRECT', 'protocol': 'freedom', 'sendThrough': '177.3.214.142'},
                    {'tag': 'BLOCK', 'protocol': 'blackhole'},
                ],
                'routing': {'rules': [{'protocol': ['bittorrent'], 'outboundTag': 'BLOCK'}]},
            },
        },
        'ip': '177.3.214.142',
    }


def probes(cached=False):
    return [
        {'probe_id': str(i), 'cached': cached, 'asn': 100 + i % 2, 'verdicts': ['tspu_block'] if i < 4 else ['ok']}
        for i in range(6)
    ]


class DetectionTests(GuardTestCase):
    def test_strict_fifty_percent(self):
        self.assertFalse(sudden_drop(100, 50, 20, 0.5))
        self.assertTrue(sudden_drop(100, 49, 20, 0.5))
        self.assertFalse(sudden_drop(10, 0, 20, 0.5))
        self.assertFalse(sudden_drop(None, 0, 20, 0.5))

    def test_night_decline_is_not_compared_to_daytime_peak(self):
        with tempfile.TemporaryDirectory() as directory:
            state = self.make_state(Path(directory))
            baseline = None
            for t in range(0, 1201, 30):
                current = 200 - t // 10
                baseline = state.sample(t, current, 300, 54)
            self.assertEqual(baseline, 110)
            self.assertFalse(sudden_drop(baseline, current, 20, 0.5))

    def test_missing_samples_do_not_trigger(self):
        with tempfile.TemporaryDirectory() as directory:
            state = self.make_state(Path(directory))
            state.sample(0, 100, 300, 54)
            self.assertIsNone(state.sample(300, 0, 300, 54))

    def test_complete_window(self):
        with tempfile.TemporaryDirectory() as directory:
            state = self.make_state(Path(directory))
            for t in range(0, 300, 30):
                state.sample(t, 100, 300, 54)
            self.assertEqual(state.sample(300, 20, 300, 54), 100)


class CheburTests(unittest.TestCase):
    def test_config_accepts_missing_chebur_token(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            reserves = path / 'reserves.json'
            reserves.write_text('[]')
            raw = json.loads(Path('scripts/fi03_guard/config.example.json').read_text())
            raw['reserve_file'] = str(reserves)
            config_file = path / 'config.json'
            config_file.write_text(json.dumps(raw))
            env = {
                'PANEL_API_TOKEN': 'panel',
                'TELEGRAM_BOT_TOKEN': 'telegram',
                'FI03_TEST_AUTH': 'test',
                'TELEGRAM_ADMIN_IDS': '123',
                'TELEGRAM_CHAT_ID': '-1001',
            }
            with patch.dict('os.environ', env, clear=True):
                self.assertEqual(Config.load(config_file).chebur_token, '')

    def test_no_token_only_checks_lists_even_without_context(self):
        config = cfg()
        config.chebur_token = ''
        checker = Cheburcheck(config)
        self.addCleanup(checker.client.close)
        for listed in (True, False, None):
            with patch('scripts.fi03_guard.clients.http_json', return_value={'blocked': listed}) as request:
                with patch.object(checker.client, 'stream') as stream:
                    verdict = checker.check('185.216.71.203')
            self.assertTrue(verdict.manual_required)
            self.assertFalse(verdict.blocked)
            self.assertIs(verdict.list_blocked, listed)
            request.assert_called_once()
            stream.assert_not_called()

    def test_invalid_token_does_not_fall_back_to_manual(self):
        checker = Cheburcheck(cfg())
        self.addCleanup(checker.client.close)
        checker.client.close()
        checker.client = httpx.Client(
            transport=httpx.MockTransport(
                lambda request: (
                    httpx.Response(200, json={'id': 'context'})
                    if request.url.path.endswith('/check')
                    else httpx.Response(403)
                )
            )
        )
        self.addCleanup(checker.client.close)
        with self.assertRaises(GuardError):
            checker.check('185.216.71.203')

    def test_fresh_dynamic_block_confirmed(self):
        self.assertTrue(probe_verdict(probes(), True, cfg()).blocked)

    def test_cache_cannot_approve(self):
        verdict = probe_verdict(probes(True), True, cfg())
        self.assertFalse(verdict.blocked)
        self.assertEqual(verdict.cached, 6)

    def test_missing_cached_flag_cannot_approve(self):
        data = probes()
        for row in data:
            del row['cached']
        self.assertFalse(probe_verdict(data, True, cfg()).blocked)

    def test_incomplete_stream_cannot_approve(self):
        self.assertFalse(probe_verdict(probes(), False, cfg()).blocked)

    def test_duplicate_scanners_and_missing_operators(self):
        self.assertFalse(probe_verdict(probes()[:1] * 10, True, cfg()).blocked)
        data = probes()
        for row in data:
            row['asn'] = 100
        self.assertFalse(probe_verdict(data, True, cfg()).blocked)

    def test_uncertain_not_blocked(self):
        data = probes()
        for row in data:
            row['verdicts'] = ['uncertain']
        self.assertFalse(probe_verdict(data, True, cfg()).blocked)

    def test_sse_named_multiline_and_comments(self):
        events = list(
            parse_sse(
                [
                    ': ping',
                    'event: result',
                    'data: {"probe_id":',
                    'data: "42"}',
                    '',
                    'event: done',
                    'data: {"status":"done"}',
                    '',
                ]
            )
        )
        self.assertEqual(events, [('result', {'probe_id': '42'}), ('done', {'status': 'done'})])


class StateTests(GuardTestCase):
    def test_one_time_claim_and_rejection(self):
        with tempfile.TemporaryDirectory() as directory:
            state = self.make_state(Path(directory))
            key = state.create({}, 60)
            self.assertTrue(state.claim(key, False))
            self.assertFalse(state.claim(key, True))
            self.assertEqual(state.incident(key)['status'], 'rejected')

    def test_pending_expiry(self):
        with tempfile.TemporaryDirectory() as directory:
            state = self.make_state(Path(directory))
            key = state.create({}, -1)
            self.assertFalse(state.claim(key, True))
            self.assertFalse(state.busy())

    def test_crash_locks_mutations_and_expires_buttons(self):
        with tempfile.TemporaryDirectory() as directory:
            state = self.make_state(Path(directory))
            key = state.create({}, 60)
            state.claim(key, True)
            recovered = self.make_state(Path(directory))
            self.assertEqual(recovered.incident(key)['status'], 'needs_review')
            self.assertTrue(recovered.busy())
            self.assertFalse(recovered.claim(key, True))

    def test_pending_not_replayed_after_restart(self):
        with tempfile.TemporaryDirectory() as directory:
            state = self.make_state(Path(directory))
            key = state.create({}, 60)
            recovered = self.make_state(Path(directory))
            self.assertEqual(recovered.incident(key)['status'], 'expired')

    def test_used_persists(self):
        with tempfile.TemporaryDirectory() as directory:
            self.make_state(Path(directory)).consume('8.8.8.8')
            self.assertEqual(self.make_state(Path(directory)).used(), {'8.8.8.8'})


class ApiTests(unittest.TestCase):
    def test_http_errors_do_not_expose_secrets(self):
        transport = httpx.MockTransport(lambda request: httpx.Response(403, json={'token': 'secret'}))
        with httpx.Client(transport=transport) as client, self.assertRaises(GuardError) as error:
            http_json(client, 'GET', 'https://example.com/token-secret')
        self.assertNotIn('secret', str(error.exception))

    def test_stale_metric_is_not_zero(self):
        panel = Panel(cfg())
        with (
            patch(
                'scripts.fi03_guard.clients.http_json',
                side_effect=[
                    {'status': 'success', 'data': {'result': [{'value': [time.time(), '0']}]}},
                    {'status': 'success', 'data': {'result': [{'value': [time.time(), str(time.time() - 500)]}]}},
                ],
            ),
            self.assertRaises(GuardError),
        ):
            panel.online()

    def test_duplicate_metric_rejected(self):
        panel = Panel(cfg())
        with (
            patch(
                'scripts.fi03_guard.clients.http_json',
                return_value={
                    'status': 'success',
                    'data': {'result': [{'value': [0, '2']}, {'value': [0, '2']}]},
                },
            ),
            self.assertRaises(GuardError),
        ):
            panel.online()

    def test_disabled_host_and_shared_profile_rejected(self):
        panel = Panel(cfg())
        data = snapshot()
        data['host']['isDisabled'] = True
        panel.api = Mock(side_effect=[data['node'], data['host'], data['profile']])
        with self.assertRaises(GuardError):
            panel.snapshot()
        data['host']['isDisabled'] = False
        panel.api = Mock(
            side_effect=[
                data['node'],
                data['host'],
                data['profile'],
                [
                    {'uuid': 'another-node', 'configProfile': {'activeConfigProfileUuid': PROFILE_UUID}},
                ],
            ]
        )
        with self.assertRaises(GuardError):
            panel.snapshot()

    def test_minimal_profile_change_preserves_other_settings(self):
        old = snapshot()['profile']['config']
        untouched = copy.deepcopy(old)
        changed = switched_config(old, Endpoint('8.8.8.8', 'reserve.example.com'))
        self.assertEqual(old, untouched)
        self.assertEqual(changed['routing'], old['routing'])
        self.assertEqual(changed['outbounds'][1], old['outbounds'][1])
        self.assertEqual(changed['outbounds'][0]['sendThrough'], '8.8.8.8')

    def test_reserve_injection_rejected(self):
        for ip, domain in [
            ('127.0.0.1', 'reserve.example.com'),
            ('8.8.8.8', 'x; reboot'),
            ('8.8.8.8', '../bad'),
            ('8.8.8.8', '-bad.example.com'),
        ]:
            with self.assertRaises(ValueError):
                Endpoint.parse({'ip': ip, 'domain': domain})


class RotationTests(GuardTestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.state = self.make_state(Path(self.directory.name))
        self.service = Service(cfg(), self.state)
        self.current = snapshot()
        self.endpoint = Endpoint('8.8.8.8', 'reserve.example.com')
        self.service.cfg.reserves = Mock(return_value=[self.endpoint])
        self.service.telegram = Mock()
        self.service.remote = Mock()
        self.service.remote.call.return_value = {'ok': True, 'backup': '/node/backup'}
        self.service.panel = Mock()
        self.service.panel.snapshot.side_effect = lambda: copy.deepcopy(self.current)
        self.service.chebur = Mock()
        self.service.chebur.check.return_value = probe_verdict(probes(), True, cfg())

    def incident(self):
        key = self.state.create(
            {
                'snapshot': copy.deepcopy(self.current),
                'fingerprint': fingerprint(self.current),
                'endpoint': {'ip': self.endpoint.ip, 'domain': self.endpoint.domain},
                'checked_at': time.time(),
            },
            60,
        )
        self.state.claim(key, True)
        return key

    def apply(self):
        self.service.panel.patch_profile.side_effect = lambda value: self.current['profile'].update(config=value)
        self.service.panel.patch_host.side_effect = lambda value: self.current['host'].update(value)

    def test_observe_never_asks_approval_or_mutates(self):
        self.service.cfg.raw['mode'] = 'observe'
        self.service.check('drop')
        self.service.remote.call.assert_not_called()
        self.service.panel.patch_profile.assert_not_called()
        self.assertIsNone(self.state.latest())

    def test_check_only_proposes_after_fresh_block_and_preflight(self):
        self.service.check('drop')
        self.assertEqual(self.state.latest()[1], 'pending')
        self.assertEqual(self.service.remote.call.call_args.args[0], 'preflight')
        self.service.panel.patch_profile.assert_not_called()
        self.service.panel.patch_host.assert_not_called()

    def test_no_token_requests_explicit_manual_confirmation_without_mutation(self):
        self.service.cfg.chebur_token = ''
        self.service.chebur.check.return_value = Verdict(False, 0, 0, 0, 0, False, True, False)
        self.service.check('drop')
        key = self.state.latest()[0]
        self.assertEqual(self.state.incident(key)['status'], 'pending')
        self.assertTrue(self.state.incident(key)['payload']['verdict']['manual_required'])
        text = self.service.telegram.send.call_args.args[0]
        self.assertIn('только после ручной проверки', text)
        self.assertIn('https://cheburcheck.ru/', text)
        self.service.remote.call.assert_called_once()
        self.assertEqual(self.service.remote.call.call_args.args[0], 'preflight')
        self.service.panel.patch_profile.assert_not_called()
        self.service.panel.patch_host.assert_not_called()

    def test_no_token_observe_notifies_without_approval(self):
        self.service.cfg.raw['mode'] = 'observe'
        self.service.cfg.chebur_token = ''
        self.service.chebur.check.return_value = Verdict(False, 0, 0, 0, 0, False, True)
        self.service.check('drop')
        self.assertIsNone(self.state.latest())
        self.service.remote.call.assert_not_called()
        self.assertIn('https://cheburcheck.ru/', self.service.telegram.send.call_args.args[0])

    def test_inconclusive_scanners_do_not_request_manual_fallback(self):
        self.service.chebur.check.return_value = probe_verdict(probes(True), True, cfg())
        self.service.check('drop')
        self.assertIsNone(self.state.latest())
        self.service.remote.call.assert_not_called()

    def test_unauthorized_callback_does_nothing(self):
        key = self.incident()
        self.state.finish(key, 'pending')
        self.service.handle_update(
            {
                'callback_query': {
                    'id': '1',
                    'from': {'id': 999},
                    'message': {'chat': {'id': -1001}},
                    'data': f'yes:{key}',
                }
            }
        )
        self.assertEqual(self.state.incident(key)['status'], 'pending')
        self.service.remote.call.assert_not_called()

    def test_wrong_chat_does_nothing(self):
        self.service.handle_update({'message': {'from': {'id': 123}, 'chat': {'id': 999}, 'text': '/check'}})
        self.service.chebur.check.assert_not_called()

    def test_config_drift_stops_before_mutation(self):
        key = self.incident()
        self.current['host']['address'] = 'edited.example.com'
        self.service.rotate(key)
        self.assertEqual(self.state.incident(key)['status'], 'aborted')
        self.service.remote.call.assert_not_called()
        self.service.panel.patch_profile.assert_not_called()

    def test_success_preserves_uuid_and_updates_sni(self):
        key = self.incident()
        self.apply()
        with patch('scripts.fi03_guard.service.test_tunnel') as tunnel:
            self.service.rotate(key)
        self.assertEqual(self.state.incident(key)['status'], 'completed')
        self.assertEqual(self.current['host']['uuid'], HOST_UUID)
        self.service.panel.patch_host.assert_called_once_with(
            {'address': self.endpoint.domain, 'sni': self.endpoint.domain}
        )
        self.assertEqual(tunnel.call_count, 2)
        self.assertTrue((self.state.directory / 'backups' / key / 'recovery.json').exists())
        final = self.service.telegram.send.call_args.args[0]
        self.assertIn('IP и домен хоста поменялись', final)

    def test_absent_sni_not_silently_added(self):
        self.current['host']['sni'] = None
        key = self.incident()
        self.apply()
        with patch('scripts.fi03_guard.service.test_tunnel'):
            self.service.rotate(key)
        self.service.panel.patch_host.assert_called_once_with({'address': self.endpoint.domain})

    def test_management_address_reconnect_is_waited_for(self):
        key = self.incident()
        self.apply()
        self.service.cfg.raw['update_node_address'] = True
        reconnect = [False]

        def patch_node(method, path, data):
            self.assertEqual((method, path, data['uuid']), ('PATCH', 'nodes', NODE_UUID))
            self.current['node']['address'] = data['address']
            reconnect[0] = True

        def read():
            if reconnect[0]:
                reconnect[0] = False
                raise GuardError('temporarily disconnected')
            return copy.deepcopy(self.current)

        self.service.panel.api.side_effect = patch_node
        self.service.panel.snapshot.side_effect = read
        with patch('scripts.fi03_guard.service.test_tunnel'), patch('scripts.fi03_guard.service.time.sleep'):
            self.service.rotate(key)
        self.assertEqual(self.state.incident(key)['status'], 'completed')
        self.assertEqual(self.current['node']['address'], self.endpoint.ip)

    def test_ambiguous_patch_failure_blocks_next_reserve(self):
        key = self.incident()
        self.service.panel.patch_profile.side_effect = GuardError('timeout')
        self.service.rotate(key)
        self.assertEqual(self.state.incident(key)['status'], 'needs_review')
        self.assertTrue(self.state.busy())
        self.assertIn(self.endpoint.ip, self.state.used())
        self.service.panel.patch_host.assert_not_called()

    def test_failed_tunnel_does_not_publish_host_or_retry_reserve(self):
        key = self.incident()
        self.apply()
        with patch('scripts.fi03_guard.service.test_tunnel', side_effect=GuardError('tunnel failed')):
            self.service.rotate(key)
        self.service.panel.patch_host.assert_not_called()
        self.assertEqual(self.state.incident(key)['status'], 'needs_review')

    def test_no_duplicate_reserve_attempt(self):
        self.state.consume(self.endpoint.ip)
        self.service.check('drop')
        self.assertIsNone(self.state.latest())
        self.service.remote.call.assert_not_called()


if __name__ == '__main__':
    unittest.main()
