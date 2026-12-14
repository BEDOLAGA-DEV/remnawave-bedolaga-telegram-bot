from __future__ import annotations

import json
import logging
import threading
import time
from dataclasses import asdict

from .clients import Cheburcheck, GuardError, Panel, Telegram, fingerprint
from .config import HOST_UUID, NODE_UUID, PROFILE_UUID, Config, Endpoint
from .remote import Remote, switched_config, test_tunnel
from .state import State


log = logging.getLogger('fi03_guard')


def sudden_drop(baseline: int | None, current: int, minimum: float, ratio: float) -> bool:
    return baseline is not None and baseline >= minimum and current < baseline * (1 - ratio)


class Service:
    def __init__(self, cfg: Config, state: State):
        self.cfg, self.state = cfg, state
        self.panel, self.chebur, self.telegram, self.remote = Panel(cfg), Cheburcheck(cfg), Telegram(cfg), Remote(cfg)
        self.stop = threading.Event()
        self.check_lock = threading.Lock()

    def notify(self, incident, text):
        self.state.event(incident, text)
        self.telegram.send(text)

    def status(self) -> str:
        latest = self.state.latest()
        sample = self.state.get('last_sample')
        return (
            f'FI_03 guard: {self.cfg.raw.get("mode", "observe")}\n'
            f'Проверка: {"сканеры API" if self.cfg.chebur_token else "списки + ручное подтверждение блокировки"}\n'
            f'Онлайн: {sample}\nПоследний перенос/запрос: {latest}\n'
            f'Использовано резервов: {len(self.state.used())}\n'
            'Балансировщик, другие хосты и сетевые адреса ОС не изменяются.'
        )

    def check(self, reason: str):
        if not self.check_lock.acquire(blocking=False):
            return
        try:
            if self.state.busy():
                return
            now = time.time()
            if now - self.state.get('last_attempt', 0) < self.cfg.number('cooldown_seconds', 3600):
                return
            if now - self.state.get('last_chebur', 0) < self.cfg.number('chebur_interval_seconds', 900):
                return
            snapshot = self.panel.snapshot()
            self.state.set('last_chebur', now)
            verdict = self.chebur.check(snapshot['ip'])
            self.state.event(None, verdict.summary())
            manual = verdict.manual_required
            instructions = (
                f'\nПроверь IP {snapshot["ip"]} вручную на https://cheburcheck.ru/ . '
                'Отсутствие IP в списках не доказывает доступность.'
                if manual
                else ''
            )
            if not verdict.blocked and not manual:
                self.notify(
                    None,
                    f'FI_03: {reason}\n{verdict.summary()}\n'
                    'Свежих подтверждений блокировки недостаточно. Ничего не меняю.',
                )
                return
            if self.cfg.raw.get('mode', 'observe') != 'armed':
                self.notify(
                    None,
                    f'FI_03: {reason}\n{verdict.summary()}{instructions}\n'
                    'Режим observe: подтверждение и перенос отключены.',
                )
                return
            used = self.state.used()
            endpoint = next((e for e in self.cfg.reserves() if e.ip != snapshot['ip'] and e.ip not in used), None)
            if endpoint is None:
                self.notify(
                    None, f'FI_03: свободных резервов нет.\n{verdict.summary()}{instructions}\nНичего не меняю.'
                )
                return
            self.remote.call('preflight', endpoint, '0000000000000000', snapshot['ip'])
            switched_config(snapshot['profile']['config'], endpoint)  # refuse unsupported config before approval
            payload = {
                'snapshot': snapshot,
                'fingerprint': fingerprint(snapshot),
                'endpoint': asdict(endpoint),
                'reason': reason,
                'verdict': asdict(verdict),
                'checked_at': time.time(),
            }
            key = self.state.create(payload, self.cfg.number('approval_seconds', 600))
            try:
                self.telegram.send(
                    f'Разрешить перенос FI_03?\n{reason}\n{verdict.summary()}{instructions}\n'
                    + (
                        'Нажимай «Разрешить перенос» только после ручной проверки: '
                        'этим ты подтверждаешь блокировку и разрешаешь изменения.\n'
                        if manual
                        else ''
                    )
                    + f'Было: {snapshot["ip"]} / {snapshot["host"]["address"]}\n'
                    f'Будет: {endpoint.ip} / {endpoint.domain}\n'
                    f'Хост: {HOST_UUID}\n'
                    f'Разрешение действует {int(self.cfg.number("approval_seconds", 600) / 60)} мин.\n'
                    'Будет выпущен сертификат, обновлены профиль и этот хост. '
                    'Другие хосты/балансировщик не меняются. Обновление профиля может прервать соединения.',
                    key,
                )
            except Exception:
                self.state.finish(key, 'notification_failed')
                raise
        finally:
            self.check_lock.release()

    def rotate(self, key: str):
        incident = self.state.incident(key)
        payload = incident['payload']
        endpoint = Endpoint.parse(payload['endpoint'])
        old = payload['snapshot']
        mutations_started = False
        self.state.set('last_attempt', time.time())
        try:
            if incident['status'] != 'running':
                raise GuardError('Нет принятого одноразового разрешения на перенос')
            if self.cfg.raw.get('mode', 'observe') != 'armed':
                raise GuardError('Перенос запрещён в режиме observe')
            self.notify(key, 'FI_03 · 1/7 Проверяю срок разрешения, состояние профиля, резервный IP и DNS.')
            if time.time() > incident['expires']:
                raise GuardError('Разрешение истекло')
            if fingerprint(self.panel.snapshot()) != payload['fingerprint']:
                raise GuardError('Настройки изменились после запроса разрешения; нужен новый запрос')
            if endpoint not in self.cfg.reserves() or endpoint.ip in self.state.used():
                raise GuardError('Резерв удалён из списка или уже использован')
            # Confirm fresh evidence is still within the approval lifetime; never reuse after expiry.
            if time.time() - payload['checked_at'] > self.cfg.number('approval_seconds', 600):
                raise GuardError('Результат проверки блокировки устарел')
            self.remote.call('preflight', endpoint, key, old['ip'])
            new_config = switched_config(old['profile']['config'], endpoint)
            # Save full recovery material before any changes, private to the service account.
            backup = self.state.directory / 'backups' / key
            backup.mkdir(mode=0o700, parents=True, exist_ok=False)
            recovery = {
                'node_uuid': NODE_UUID,
                'host_uuid': HOST_UUID,
                'profile_uuid': PROFILE_UUID,
                'old': old,
                'new_endpoint': asdict(endpoint),
                'new_config': new_config,
            }
            file = backup / 'recovery.json'
            file.write_text(json.dumps(recovery, ensure_ascii=False, indent=2))
            file.chmod(0o600)
            self.notify(key, f'FI_03 · 2/7 Бэкап панели сохранён: {backup}. Выпускаю сертификат через SSH/webroot.')
            mutations_started = True
            result = self.remote.call('certificate', endpoint, key, old['ip'])
            self.notify(
                key,
                f'FI_03 · 3/7 Сертификат проверен. Бэкап ноды: {result["backup"]}. '
                'Повторно проверяю конфигурацию перед изменением профиля.',
            )
            if fingerprint(self.panel.snapshot()) != payload['fingerprint']:
                raise GuardError('Администратор изменил настройки во время выпуска сертификата')
            # Never reuse a possibly partially applied endpoint automatically, even on timeout/crash.
            self.state.consume(endpoint.ip)
            self.state.consume(old['ip'])
            self.state.event(key, 'PATCH profile requested')
            self.panel.patch_profile(new_config)
            self.notify(key, 'FI_03 · 4/7 Профиль отправлен: новый сертификат и sendThrough. Жду применения на ноде.')
            deadline = time.monotonic() + 120
            while True:
                try:
                    self.remote.call('verify', endpoint, key, old['ip'])
                    break
                except GuardError:
                    if time.monotonic() >= deadline:
                        raise GuardError(
                            'Нода не подтвердила новые пути сертификата/sendThrough за 120 секунд'
                        ) from None
                    time.sleep(5)
            # Confirm profile readback, node availability, and absence of concurrent host edits.
            current = self.panel.snapshot()
            if current['profile']['config'] != new_config or current['host'] != old['host']:
                raise GuardError('Профиль/хост отличаются от ожидаемых после применения; нужна проверка')
            self.notify(key, 'FI_03 · 5/7 Нода подтвердила конфиг и UDP 443. Проверяю настоящий Hysteria-туннель.')
            test_tunnel(self.cfg, endpoint)
            fields = {'address': endpoint.domain}
            if old['host'].get('sni'):
                fields['sni'] = endpoint.domain
            self.state.event(key, 'PATCH host requested')
            self.panel.patch_host(fields)
            if self.cfg.raw.get('update_node_address', False):
                self.state.event(key, 'PATCH node address requested')
                self.panel.api('PATCH', 'nodes', {'uuid': NODE_UUID, 'address': endpoint.ip})
            self.notify(key, 'FI_03 · 6/7 Хост обновлён с сохранением UUID. Проверяю результат через API и Hysteria.')
            # A management address update may briefly mark the node disconnected.
            deadline = time.monotonic() + 120
            while True:
                try:
                    current = self.panel.snapshot()
                    break
                except GuardError:
                    if time.monotonic() >= deadline:
                        raise GuardError('После обновления адреса нода не подтвердила доступность') from None
                    time.sleep(5)
            if any(current['host'].get(k) != v for k, v in fields.items()):
                raise GuardError('Панель не подтвердила адрес/SNI хоста')
            if self.cfg.raw.get('update_node_address', False) and current['node']['address'] != endpoint.ip:
                raise GuardError('Панель не подтвердила адрес управления нодой')
            if current['profile']['config'] != new_config:
                raise GuardError('Профиль изменился во время финальной проверки')
            test_tunnel(self.cfg, endpoint)
            self.state.finish(key, 'completed')
            self.state.set('last_success', time.time())
            message = (
                f'FI_03 · 7/7 Успешно: IP и домен хоста поменялись.\n'
                f'Было: {old["ip"]} / {old["host"]["address"]}\n'
                f'Стало: {endpoint.ip} / {endpoint.domain}\n'
                f'UUID хоста сохранён: {HOST_UUID}\n'
                'Сертификат и Hysteria проверены с панели. Доступность из всех сетей РФ не гарантируется.\n'
                'Клиентам нужно обновить подписку. Balancer EU не изменялся.'
            )
            self.state.set('undelivered_success', message)
            self.telegram.send(message)
            self.state.set('undelivered_success', None)
        except Exception as exc:
            if self.state.incident(key)['status'] == 'completed':
                log.error('Rotation completed; Telegram notification pending')
                return
            self.state.finish(key, 'needs_review' if mutations_started else 'aborted')
            reason = str(exc) if isinstance(exc, GuardError) else type(exc).__name__
            message = (
                f'FI_03 · перенос остановлен: {reason}.\n'
                f'Запрос: {key}. Изменения начаты: {mutations_started}.\n'
                'Следующий резерв автоматически не используется. '
                'Автоматического отката нет; бэкап и журнал сохранены. Нужна ручная проверка.'
            )
            self.state.event(key, message)
            try:
                self.telegram.send(message)
            except GuardError:
                log.error('Incident %s requires review; Telegram unavailable', key)

    def monitor(self):
        while not self.stop.is_set():
            try:
                message = self.state.get('undelivered_success')
                if message:
                    self.telegram.send(message)
                    self.state.set('undelivered_success', None)
                self.state.busy()  # expire old approvals even if metrics are temporarily unavailable
                online = self.panel.online()
                now = time.time()
                baseline = self.state.sample(
                    now, online, self.cfg.number('window_seconds', 300), self.cfg.number('poll_seconds', 30) * 1.8
                )
                self.state.set('last_sample', {'at': now, 'online': online, 'baseline': baseline})
                if sudden_drop(
                    baseline, online, self.cfg.number('minimum_baseline', 20), self.cfg.number('drop_ratio', 0.5)
                ):
                    self.check(f'Онлайн упал с {baseline} до {online} за 5 минут.')
            except Exception as exc:
                reason = str(exc) if isinstance(exc, GuardError) else type(exc).__name__
                log.warning('Monitor: %s', reason)
                if time.time() - self.state.get('last_error_notice', 0) > 900:
                    self.state.set('last_error_notice', time.time())
                    try:
                        self.telegram.send(f'FI_03 guard: {reason}. Автоперенос не выполняется.')
                    except GuardError:
                        pass
            self.stop.wait(self.cfg.number('poll_seconds', 30))

    def handle_update(self, update):
        callback = update.get('callback_query')
        message = (callback or {}).get('message') or update.get('message') or {}
        actor = (callback or message).get('from', {}).get('id')
        if actor not in self.cfg.admins or message.get('chat', {}).get('id') != self.cfg.chat_id:
            return
        if callback:
            data = callback.get('data', '')
            action, _, key = data.partition(':')
            if action not in ('yes', 'no'):
                return
            accepted = self.state.claim(key, action == 'yes')
            try:
                self.telegram.call(
                    'answerCallbackQuery',
                    callback_query_id=callback['id'],
                    text='Принято' if accepted else 'Запрос уже обработан или истёк',
                )
            except GuardError:
                log.warning('Callback acknowledgement unavailable; durable decision is preserved')
            if accepted:
                self.state.event(key, f'Approval={action}; admin={actor}')
                if action == 'yes':
                    threading.Thread(target=self.rotate, args=(key,), daemon=True).start()
                else:
                    self.state.set('last_attempt', time.time())
                    self.notify(key, 'FI_03: перенос отклонён. Ничего не меняю.')
            return
        command = message.get('text', '').split('@')[0].strip()
        if command in ('/start', '/status'):
            self.telegram.send(self.status())
        elif command == '/check':
            self.telegram.send('FI_03: запрашиваю проверку (если нет активного запроса/cooldown).')
            threading.Thread(target=self.safe_check, daemon=True).start()
        elif command == '/reserves':
            self.telegram.send(
                '\n'.join(
                    f'{e.ip} / {e.domain} — {"использован" if e.ip in self.state.used() else "резерв"}'
                    for e in self.cfg.reserves()
                )
                or 'Список резервов пуст'
            )

    def safe_check(self):
        try:
            self.check('Ручная проверка администратором.')
        except Exception as exc:
            reason = str(exc) if isinstance(exc, GuardError) else type(exc).__name__
            try:
                self.telegram.send(f'FI_03: проверка не завершена: {reason}. Ничего не меняю.')
            except GuardError:
                log.error('Manual check failed; Telegram unavailable')

    def run(self):
        self.telegram.send(self.status() + '\nКоманды: /status /check /reserves')
        threading.Thread(target=self.monitor, daemon=True).start()
        while not self.stop.is_set():
            try:
                updates = self.telegram.call(
                    'getUpdates',
                    offset=self.state.get('telegram_offset', 0),
                    timeout=30,
                    allowed_updates=['message', 'callback_query'],
                )
                for update in updates:
                    # Advance durably before executing: replay cannot repeat a mutation after a crash.
                    self.state.set('telegram_offset', update['update_id'] + 1)
                    self.handle_update(update)
            except Exception as exc:
                log.warning('Telegram polling: %s', type(exc).__name__)
                self.stop.wait(5)
