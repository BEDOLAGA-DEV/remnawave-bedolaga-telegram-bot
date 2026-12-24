"""Оркестратор стенда E2E: `python e2e/stand.py up|test|down|run|status`.

* ``up``   — блокировка PostgreSQL, секреты, сборка образов, панель Remnawave
  с админом и API-токеном, бот и кабинет. Блокировка остаётся до ``down``.
* ``test`` — pytest-сценарии бота (``e2e/tests``) и Playwright-набор кабинета
  против поднятого стенда; артефакты — в ``e2e/.run/artifacts/<время>/``.
* ``down`` — логи контейнеров в артефакты, ``down -v``, удаление собранных
  образов, снятие блокировки.
* ``run``  — up → test → down; down и снятие блокировки выполняются всегда.

Только стандартная библиотека и httpx/cryptography из зависимостей бота.
"""

from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import json
import os
import secrets
import shutil
import signal
import string
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import httpx


E2E_DIR = Path(__file__).resolve().parent
REPO_ROOT = E2E_DIR.parent
RUN_DIR = E2E_DIR / '.run'
ENV_FILE = RUN_DIR / 'stand.env'
STAND_FILE = RUN_DIR / 'stand.json'
CERTS_DIR = RUN_DIR / 'certs'
ARTIFACTS_ROOT = RUN_DIR / 'artifacts'
LOCK_MARKER = RUN_DIR / 'lock-held'
COMPOSE_FILE = E2E_DIR / 'docker-compose.e2e.yml'

PROJECT = os.environ.get('E2E_PROJECT', 'bedolaga-e2e')
LOCK_DIR = Path(os.environ.get('E2E_PG_LOCK', '/tmp/bedolaga-pg.lock'))  # noqa: S108
LOCK_TIMEOUT = int(os.environ.get('E2E_LOCK_TIMEOUT', '3600'))
BOT_IMAGE = 'bedolaga-e2e-bot:local'
CABINET_IMAGE = 'bedolaga-e2e-cabinet:local'

PORTS = {
    'bot': int(os.environ.get('E2E_PORT_BOT', '47080')),
    'panel': int(os.environ.get('E2E_PORT_PANEL', '47030')),
    'fakes_tg': int(os.environ.get('E2E_PORT_FAKES_TG', '47081')),
    'fakes_pay': int(os.environ.get('E2E_PORT_FAKES_PAY', '47082')),
    'cabinet': int(os.environ.get('E2E_PORT_CABINET', '47173')),
    'bot_db': int(os.environ.get('E2E_PORT_BOT_DB', '47432')),
    'bot_redis': int(os.environ.get('E2E_PORT_BOT_REDIS', '47379')),
    'panel_db': int(os.environ.get('E2E_PORT_PANEL_DB', '47433')),
}
PANEL_PROXY_HEADERS = {'X-Forwarded-Proto': 'https', 'X-Forwarded-For': '127.0.0.1'}


def log(message: str) -> None:
    print(f'[e2e {dt.datetime.now().strftime("%H:%M:%S")}] {message}', flush=True)


def _token(length: int = 32, alphabet: str = string.ascii_letters + string.digits) -> str:
    return ''.join(secrets.choice(alphabet) for _ in range(length))


def cabinet_dir() -> Path:
    candidates = [
        os.environ.get('E2E_CABINET_DIR'),
        str(REPO_ROOT.parent / 'bedolaga-cabinet'),
        str(Path.home() / 'WebstormProjects' / 'bedolaga-cabinet'),
    ]
    for candidate in candidates:
        if candidate and (Path(candidate) / 'package.json').is_file():
            return Path(candidate).resolve()
    raise SystemExit('Каталог кабинета не найден: задайте E2E_CABINET_DIR=/path/to/bedolaga-cabinet')


# ------------------------------------------------------------------ docker ---


def compose_env(stand: dict[str, Any] | None = None) -> dict[str, str]:
    env = dict(os.environ)
    env['E2E_PROJECT'] = PROJECT
    env['E2E_BOT_IMAGE'] = BOT_IMAGE
    env['E2E_CABINET_IMAGE'] = CABINET_IMAGE
    for name, port in PORTS.items():
        env[f'E2E_PORT_{name.upper()}'] = str(port)
    stand = stand or (load_stand() if STAND_FILE.exists() else None)
    if stand:
        env['E2E_CABINET_DIR'] = stand['cabinet_dir']
        for key in ('bot_db_password', 'bot_redis_password', 'panel_db_password', 'panel_app_secret'):
            env[f'E2E_{key.upper()}'] = stand['secrets'][key]
        env['E2E_PANEL_METRICS_PASSWORD'] = stand['secrets']['panel_metrics_password']
    else:
        # down без стенда: compose всё равно требует переменные из файла.
        for key in ('BOT_DB_PASSWORD', 'BOT_REDIS_PASSWORD', 'PANEL_DB_PASSWORD', 'PANEL_APP_SECRET'):
            env.setdefault(f'E2E_{key}', 'unused')
        env.setdefault('E2E_PANEL_METRICS_PASSWORD', 'unused')
    return env


def compose(*args: str, stand: dict[str, Any] | None = None, check: bool = True, **kwargs: Any):
    cmd = ['docker', 'compose', '-p', PROJECT, '-f', str(COMPOSE_FILE), '--profile', 'app', *args]
    return subprocess.run(cmd, env=compose_env(stand), check=check, cwd=E2E_DIR, **kwargs)


# -------------------------------------------------------------------- lock ---


def acquire_lock() -> None:
    if LOCK_MARKER.exists() and LOCK_DIR.is_dir():
        log(f'блокировка {LOCK_DIR} уже взята этим стендом')
        return
    deadline = time.monotonic() + LOCK_TIMEOUT
    announced = False
    while True:
        try:
            LOCK_DIR.mkdir()
            break
        except FileExistsError:
            if not announced:
                log(f'жду блокировку {LOCK_DIR} (её держит другой стенд)…')
                announced = True
            if time.monotonic() > deadline:
                raise SystemExit(f'не дождались блокировки {LOCK_DIR} за {LOCK_TIMEOUT} с') from None
            time.sleep(5)
    RUN_DIR.mkdir(parents=True, exist_ok=True)
    LOCK_MARKER.write_text(str(os.getpid()), encoding='utf-8')
    log(f'блокировка {LOCK_DIR} взята')


def release_lock() -> None:
    if not LOCK_MARKER.exists():
        return
    with contextlib.suppress(FileNotFoundError, OSError):
        LOCK_DIR.rmdir()
    LOCK_MARKER.unlink(missing_ok=True)
    log(f'блокировка {LOCK_DIR} снята')


# ------------------------------------------------------------------- certs ---


def make_certs() -> None:
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    CERTS_DIR.mkdir(parents=True, exist_ok=True)
    now = dt.datetime.now(dt.UTC)
    ca_key = ec.generate_private_key(ec.SECP256R1())
    ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, 'Bedolaga E2E throwaway CA')])
    ca_cert = (
        x509.CertificateBuilder()
        .subject_name(ca_name)
        .issuer_name(ca_name)
        .public_key(ca_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(minutes=5))
        .not_valid_after(now + dt.timedelta(days=2))
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(ca_key.public_key()), critical=False)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True,
                key_cert_sign=True,
                crl_sign=True,
                content_commitment=False,
                key_encipherment=False,
                data_encipherment=False,
                key_agreement=False,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .sign(ca_key, hashes.SHA256())
    )
    leaf_key = ec.generate_private_key(ec.SECP256R1())
    leaf_cert = (
        x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, 'api.yookassa.ru')]))
        .issuer_name(ca_name)
        .public_key(leaf_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(minutes=5))
        .not_valid_after(now + dt.timedelta(days=2))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName('api.yookassa.ru')]), critical=False)
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        # Python 3.13+ проверяет цепочку строго (VERIFY_X509_STRICT): нужен AKI.
        .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()), critical=False)
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(leaf_key.public_key()), critical=False)
        .add_extension(x509.ExtendedKeyUsage([x509.oid.ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
        .sign(ca_key, hashes.SHA256())
    )
    pem = serialization.Encoding.PEM
    (CERTS_DIR / 'ca.pem').write_bytes(ca_cert.public_bytes(pem))
    (CERTS_DIR / 'fakes.pem').write_bytes(leaf_cert.public_bytes(pem))
    (CERTS_DIR / 'fakes-key.pem').write_bytes(
        leaf_key.private_bytes(pem, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    )
    for path in CERTS_DIR.iterdir():
        path.chmod(0o644)


# ------------------------------------------------------------------- stand ---


def new_stand() -> dict[str, Any]:
    bot_id = secrets.randbelow(10**9) + 6 * 10**9
    stand = {
        'project': PROJECT,
        'created_at': dt.datetime.now(dt.UTC).isoformat(),
        'cabinet_dir': str(cabinet_dir()),
        'ports': PORTS,
        'urls': {
            'bot': f'http://127.0.0.1:{PORTS["bot"]}',
            'panel': f'http://127.0.0.1:{PORTS["panel"]}',
            'fakes_tg': f'http://127.0.0.1:{PORTS["fakes_tg"]}',
            'fakes_pay': f'http://127.0.0.1:{PORTS["fakes_pay"]}',
            'cabinet': f'http://localhost:{PORTS["cabinet"]}',
        },
        'admin_telegram_id': 7_000_000_000 + secrets.randbelow(10**8),
        'admin_chat_id': -1_000_000_000_000 - secrets.randbelow(10**9),
        'secrets': {
            'bot_token': f'{bot_id}:{_token(35, string.ascii_letters + string.digits + "_-")}',
            'webhook_secret': _token(48),
            'cabinet_jwt_secret': _token(64),
            'web_api_token': _token(48),
            'bot_db_password': _token(32),
            'bot_redis_password': _token(32),
            'panel_db_password': _token(32),
            'panel_app_secret': _token(64),
            'panel_metrics_password': _token(24),
            'panel_admin_password': _token(40),
            'panel_api_token': '',
            'yookassa_shop_id': str(100000 + secrets.randbelow(800000)),
            'yookassa_secret_key': f'test_{_token(40)}',
            'platega_merchant_id': _token(16),
            'platega_secret': _token(40),
            'heleket_merchant_id': _token(16),
            'heleket_api_key': _token(48),
            'cryptobot_api_token': f'{secrets.randbelow(10**6)}:AA{_token(32)}',
            'cashera_api_key': f'pk_{_token(32)}',
            'cashera_api_secret': f'sk_{_token(40)}',
            'tribute_api_key': _token(40),
        },
    }
    return stand


def load_stand() -> dict[str, Any]:
    return json.loads(STAND_FILE.read_text(encoding='utf-8'))


def save_stand(stand: dict[str, Any]) -> None:
    RUN_DIR.mkdir(parents=True, exist_ok=True)
    STAND_FILE.write_text(json.dumps(stand, indent=2), encoding='utf-8')
    STAND_FILE.chmod(0o600)


def bot_env(stand: dict[str, Any]) -> dict[str, str]:
    s = stand['secrets']
    cabinet_url = stand['urls']['cabinet']
    return {
        # --- Telegram: фейковый Bot API, вебхук-режим ------------------------
        'BOT_TOKEN': s['bot_token'],
        'BOT_USERNAME': 'e2e_bedolaga_bot',
        'TELEGRAM_API_URL': 'http://fakes:8081',
        'BOT_RUN_MODE': 'webhook',
        'WEBHOOK_URL': 'http://bot:8080',
        'WEBHOOK_PATH': '/webhook',
        'WEBHOOK_SECRET_TOKEN': s['webhook_secret'],
        'WEBHOOK_WORKERS': '1',
        'ADMIN_IDS': str(stand['admin_telegram_id']),
        'ADMIN_NOTIFICATIONS_ENABLED': 'true',
        'ADMIN_NOTIFICATIONS_CHAT_ID': str(stand['admin_chat_id']),
        'ENABLE_LOGO_MODE': 'false',
        'MAIN_MENU_RICH_ENABLED': 'false',
        'USER_NOTIFICATIONS_RICH_ENABLED': 'false',
        'ADMIN_NOTIFICATIONS_RICH_ENABLED': 'false',
        'LANGUAGE_SELECTION_ENABLED': 'false',
        'DEFAULT_LANGUAGE': 'ru',
        'SKIP_RULES_ACCEPT': 'true',
        'SKIP_REFERRAL_CODE': 'true',
        'CHANNEL_IS_REQUIRED_SUB': 'false',
        'MENU_BUTTON_WEBAPP_ENABLED': 'false',
        # --- хранилища --------------------------------------------------------
        'DATABASE_MODE': 'postgresql',
        'POSTGRES_HOST': 'bot-db',
        'POSTGRES_PORT': '5432',
        'POSTGRES_DB': 'bot',
        'POSTGRES_USER': 'bot',
        'POSTGRES_PASSWORD': s['bot_db_password'],
        'REDIS_URL': 'redis://bot-redis:6379/0',
        'REDIS_PASSWORD': s['bot_redis_password'],
        'TZ': 'UTC',
        # --- панель -----------------------------------------------------------
        'REMNAWAVE_API_URL': 'http://panel:3000',
        'REMNAWAVE_API_KEY': s['panel_api_token'],
        'REMNAWAVE_AUTH_TYPE': 'api_key',
        'REMNAWAVE_TRAFFIC_RESET_TIMEZONE': 'UTC',
        'REMNAWAVE_AUTO_SYNC_ENABLED': 'false',
        'REMNAWAVE_WEBHOOK_ENABLED': 'false',
        # --- web API и кабинет ------------------------------------------------
        'WEB_API_ENABLED': 'true',
        'WEB_API_HOST': '0.0.0.0',
        'WEB_API_PORT': '8080',
        'WEB_API_DEFAULT_TOKEN': s['web_api_token'],
        'WEB_API_ALLOWED_ORIGINS': cabinet_url,
        'CABINET_ENABLED': 'true',
        'CABINET_URL': cabinet_url,
        'CABINET_JWT_SECRET': s['cabinet_jwt_secret'],
        'CABINET_ALLOWED_ORIGINS': f'{cabinet_url},http://127.0.0.1:{PORTS["cabinet"]}',
        'CABINET_EMAIL_AUTH_ENABLED': 'true',
        'CABINET_EMAIL_VERIFICATION_ENABLED': 'false',
        'CABINET_EMAIL_REGISTER_LIMIT_PER_MINUTE': '0',
        'CABINET_EMAIL_REGISTER_LIMIT_PER_HOUR': '0',
        'CABINET_EMAIL_REGISTER_LIMIT_PER_DAY': '0',
        'CABINET_TRUSTED_PROXIES': '10.0.0.0/8,172.16.0.0/12,192.168.0.0/16',
        'CABINET_REQUIRE_LEGAL_CONSENT': 'false',
        'DISPOSABLE_EMAIL_CHECK_ENABLED': 'false',
        # --- продажи ----------------------------------------------------------
        'SALES_MODE': 'tariffs',
        'MULTI_TARIFF_ENABLED': 'false',
        'TRIAL_DURATION_DAYS': '3',
        'TRIAL_TRAFFIC_LIMIT_GB': '10',
        'TRIAL_DEVICE_LIMIT': '2',
        'TRIAL_PAYMENT_ENABLED': 'false',
        'TRIAL_DISABLED_FOR': 'none',
        'REFERRAL_PROGRAM_ENABLED': 'true',
        'REFERRAL_COMMISSION_PERCENT': '25',
        'REFERRAL_MINIMUM_TOPUP_KOPEKS': '10000',
        'REFERRAL_FIRST_TOPUP_BONUS_KOPEKS': '10000',
        'REFERRAL_INVITER_BONUS_KOPEKS': '10000',
        # «Не хватает денег → пополнить → купить»: после пополнения корзина покупается сама.
        'AUTO_PURCHASE_AFTER_TOPUP_ENABLED': 'true',
        'RAFFLES_ENABLED': 'true',
        'RAFFLE_FREEZE_GRACE_MINUTES': '0',
        'RAFFLE_RECONCILE_INTERVAL_SECONDS': '30',
        # --- провайдеры: фейковые API в контейнере fakes ----------------------
        'REQUESTS_CA_BUNDLE': '/e2e/ca.pem',
        'YOOKASSA_ENABLED': 'true',
        'YOOKASSA_SHOP_ID': s['yookassa_shop_id'],
        'YOOKASSA_SECRET_KEY': s['yookassa_secret_key'],
        'YOOKASSA_DEFAULT_RECEIPT_EMAIL': 'receipts@example.com',
        'YOOKASSA_RETURN_URL': f'{cabinet_url}/balance',
        'YOOKASSA_HTTP_CONNECT_TIMEOUT': '3',
        'YOOKASSA_HTTP_READ_TIMEOUT': '5',
        'PLATEGA_ENABLED': 'true',
        'PLATEGA_MERCHANT_ID': s['platega_merchant_id'],
        'PLATEGA_SECRET': s['platega_secret'],
        'PLATEGA_BASE_URL': 'http://fakes:8082/platega',
        'HELEKET_ENABLED': 'true',
        'HELEKET_MERCHANT_ID': s['heleket_merchant_id'],
        'HELEKET_API_KEY': s['heleket_api_key'],
        'HELEKET_BASE_URL': 'http://fakes:8082/heleket/v1',
        'CRYPTOBOT_ENABLED': 'true',
        'CRYPTOBOT_API_TOKEN': s['cryptobot_api_token'],
        'CRYPTOBOT_BASE_URL': 'http://fakes:8082/cryptobot',
        'CASHERA_ENABLED': 'true',
        'CASHERA_API_KEY': s['cashera_api_key'],
        'CASHERA_API_SECRET': s['cashera_api_secret'],
        'CASHERA_BASE_URL': 'http://fakes:8082/cashera/api/v1',
        'TRIBUTE_ENABLED': 'true',
        'TRIBUTE_API_KEY': s['tribute_api_key'],
        'TRIBUTE_DONATE_LINK': 'https://t.me/tribute/app?startapp=e2e',
        'TELEGRAM_STARS_ENABLED': 'false',
        'PAYMENT_VERIFICATION_AUTO_CHECK_ENABLED': 'false',
        # --- тихий офлайн-режим ----------------------------------------------
        'MAINTENANCE_MODE': 'false',
        'MAINTENANCE_MONITORING_ENABLED': 'false',
        'MAINTENANCE_AUTO_ENABLE': 'false',
        'VERSION_CHECK_ENABLED': 'false',
        'BLACKLIST_CHECK_ENABLED': 'false',
        'BACKUP_AUTO_ENABLED': 'false',
        'BACKUP_SEND_ENABLED': 'false',
        'ADMIN_REPORTS_ENABLED': 'false',
        'LOG_ROTATION_ENABLED': 'false',
        'BSCHEK_ENABLED': 'false',
        'DPICHECKER_ENABLED': 'false',
        'NALOGO_ENABLED': 'false',
        'TRAFFIC_MONITORING_ENABLED': 'false',
        'TRAFFIC_FAST_CHECK_ENABLED': 'false',
        'TRAFFIC_DAILY_CHECK_ENABLED': 'false',
        'CONTESTS_ENABLED': 'false',
        'REFERRAL_CONTESTS_ENABLED': 'false',
        'DAILY_SUBSCRIPTIONS_ENABLED': 'false',
        'LOG_LEVEL': 'INFO',
    }


def write_env(stand: dict[str, Any]) -> None:
    lines = ['# Сгенерировано e2e/stand.py — одноразовые тестовые секреты стенда.']
    for key, value in bot_env(stand).items():
        if '\n' in value:
            raise ValueError(key)
        lines.append(f'{key}={value}')
    ENV_FILE.write_text('\n'.join(lines) + '\n', encoding='utf-8')
    ENV_FILE.chmod(0o600)


# ------------------------------------------------------------------- panel ---


def wait_http(url: str, *, timeout: float, what: str, ok=lambda r: r.status_code < 500, **kwargs: Any) -> None:
    deadline = time.monotonic() + timeout
    last: str = ''
    while time.monotonic() < deadline:
        try:
            response = httpx.get(url, timeout=5, **kwargs)
            if ok(response):
                return
            last = f'HTTP {response.status_code}'
        except httpx.HTTPError as error:
            last = type(error).__name__
        time.sleep(2)
    raise SystemExit(f'{what} не поднялся за {timeout:.0f} с ({last})')


def bootstrap_panel(stand: dict[str, Any]) -> None:
    base = stand['urls']['panel']
    wait_http(f'{base}/api/auth/status', timeout=240, what='панель Remnawave', headers=PANEL_PROXY_HEADERS)
    s = stand['secrets']
    with httpx.Client(base_url=base, headers=PANEL_PROXY_HEADERS, timeout=30) as client:
        response = client.post(
            '/api/auth/register', json={'username': 'e2eadmin', 'password': s['panel_admin_password']}
        )
        if response.status_code >= 400:
            response = client.post(
                '/api/auth/login', json={'username': 'e2eadmin', 'password': s['panel_admin_password']}
            )
        response.raise_for_status()
        access = response.json()['response']['accessToken']
        # Админский JWT панель принимает только с пометкой «браузер»; боту нужен API-токен.
        auth = {'Authorization': f'Bearer {access}', 'X-Remnawave-Client-Type': 'browser'}
        response = client.post('/api/tokens', json={'name': 'bedolaga-e2e', 'expiresInDays': 2}, headers=auth)
        if response.status_code >= 400:
            # Старые сборки панели: tokenName/tokenDescription.
            response = client.post(
                '/api/tokens', json={'tokenName': 'bedolaga-e2e', 'tokenDescription': 'e2e'}, headers=auth
            )
        response.raise_for_status()
        s['panel_api_token'] = response.json()['response']['token']
        api = {'Authorization': f'Bearer {s["panel_api_token"]}'}
        squads = client.get('/api/internal-squads', headers=api)
        squads.raise_for_status()
        items = squads.json()['response'].get('internalSquads') or []
        if not items:
            created = client.post('/api/internal-squads', json={'name': 'E2E-Squad', 'inbounds': []}, headers=api)
            created.raise_for_status()
            items = [created.json()['response']]
        stand['panel_squads'] = [{'uuid': item['uuid'], 'name': item['name']} for item in items]
    log(f'панель готова: админ, API-токен, сквады {[sq["name"] for sq in stand["panel_squads"]]}')


# -------------------------------------------------------------------- steps ---


def cmd_up(args: argparse.Namespace, *, cleanup_on_error: bool = True) -> None:
    acquire_lock()
    try:
        _up(args)
    except BaseException:
        if cleanup_on_error:
            log('подъём не удался — убираю стенд')
            args.collect = True
            args.keep_images = getattr(args, 'keep_images', False)
            cmd_down(args)
        raise


def _up(args: argparse.Namespace) -> None:
    if STAND_FILE.exists():
        raise SystemExit('стенд уже поднят (e2e/.run/stand.json) — сначала `make e2e-down`')
    stand = new_stand()
    RUN_DIR.mkdir(parents=True, exist_ok=True)
    (RUN_DIR / 'bot-logs').mkdir(exist_ok=True)
    (RUN_DIR / 'bot-logs').chmod(0o777)
    make_certs()
    save_stand(stand)
    write_env(stand)
    if not args.no_build:
        log('сборка образов бота и кабинета…')
        compose('build', 'bot', 'cabinet', stand=stand)
    log('старт БД, Redis, панели, фейков и edge…')
    compose('up', '-d', 'bot-db', 'bot-redis', 'panel-db', 'panel-redis', 'panel', 'fakes', 'edge', stand=stand)
    bootstrap_panel(stand)
    save_stand(stand)
    write_env(stand)
    log('старт бота и кабинета…')
    compose('up', '-d', 'bot', 'cabinet', stand=stand)
    wait_http(f'{stand["urls"]["bot"]}/health/unified', timeout=300, what='бот', ok=lambda r: r.status_code == 200)
    wait_http(stand['urls']['cabinet'], timeout=120, what='кабинет', ok=lambda r: r.status_code == 200)
    log(f'стенд поднят: кабинет {stand["urls"]["cabinet"]}, бот {stand["urls"]["bot"]}')


def artifacts_dir() -> Path:
    stamp = os.environ.get('E2E_RUN_ID') or dt.datetime.now().strftime('%Y%m%d-%H%M%S')
    path = ARTIFACTS_ROOT / stamp
    path.mkdir(parents=True, exist_ok=True)
    os.environ['E2E_RUN_ID'] = stamp
    return path


def run_pytest(out: Path, extra: list[str]) -> int:
    cmd = [
        sys.executable,
        '-m',
        'pytest',
        str(E2E_DIR / 'tests'),
        '-m',
        'e2e',
        '-p',
        'no:cacheprovider',
        '-o',
        'addopts=--strict-markers',
        f'--junitxml={out / "pytest-junit.xml"}',
        '-rA',
        *extra,
    ]
    env = dict(os.environ, E2E_STAND_FILE=str(STAND_FILE), E2E_ARTIFACTS_DIR=str(out))
    log('pytest: ' + ' '.join(cmd[3:]))
    with (out / 'pytest.log').open('w', encoding='utf-8') as fh:
        proc = subprocess.Popen(
            cmd, cwd=REPO_ROOT, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True
        )
        assert proc.stdout is not None
        for line in proc.stdout:
            sys.stdout.write(line)
            fh.write(line)
        return proc.wait()


def run_playwright(out: Path, extra: list[str]) -> int:
    stand = load_stand()
    cab = Path(stand['cabinet_dir'])
    if not (cab / 'playwright.config.ts').is_file():
        log(f'в {cab} нет playwright.config.ts — UI-набор пропущен')
        return 0
    npx = shutil.which('npx')
    if npx is None:
        log('npx не найден — UI-набор пропущен')
        return 1
    env = dict(
        os.environ,
        E2E_STAND_FILE=str(STAND_FILE),
        E2E_BASE_URL=stand['urls']['cabinet'],
        E2E_ARTIFACTS_DIR=str(out / 'playwright'),
    )
    cmd = [npx, 'playwright', 'test', *extra]
    log(f'playwright ({cab}): ' + ' '.join(cmd[1:]))
    with (out / 'playwright.log').open('w', encoding='utf-8') as fh:
        proc = subprocess.Popen(cmd, cwd=cab, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        assert proc.stdout is not None
        for line in proc.stdout:
            sys.stdout.write(line)
            fh.write(line)
        return proc.wait()


def cmd_test(args: argparse.Namespace) -> int:
    if not STAND_FILE.exists():
        raise SystemExit('стенд не поднят: сначала `make e2e-up`')
    out = artifacts_dir()
    code = 0
    if args.suite in {'all', 'bot'}:
        code |= run_pytest(out, args.pytest_args or [])
    if args.suite in {'all', 'ui'}:
        code |= run_playwright(out, args.playwright_args or []) << 1
    collect_logs(out)
    log(f'артефакты: {out}')
    return code


def collect_logs(out: Path) -> None:
    if not STAND_FILE.exists():
        return
    logs = out / 'containers'
    logs.mkdir(parents=True, exist_ok=True)
    services = compose('ps', '-a', '--services', check=False, capture_output=True, text=True).stdout.split()
    for service in services:
        with (logs / f'{service}.log').open('w', encoding='utf-8') as fh:
            compose('logs', '--no-color', '--timestamps', service, check=False, stdout=fh, stderr=subprocess.STDOUT)
    bot_logs = RUN_DIR / 'bot-logs'
    if bot_logs.is_dir():
        shutil.copytree(bot_logs, logs / 'bot-app-logs', dirs_exist_ok=True)


def cmd_down(args: argparse.Namespace) -> None:
    try:
        if STAND_FILE.exists() and args.collect:
            collect_logs(artifacts_dir())
        log('остановка и удаление контейнеров, томов и сетей стенда…')
        compose('down', '-v', '--remove-orphans', '--timeout', '15', check=False)
        if not args.keep_images:
            for image in (BOT_IMAGE, CABINET_IMAGE):
                subprocess.run(['docker', 'image', 'rm', '-f', image], check=False, capture_output=True)
            log('собранные образы стенда удалены')
        for path in (ENV_FILE, STAND_FILE, RUN_DIR / 'bot-logs'):
            if path.is_dir():
                shutil.rmtree(path, ignore_errors=True)
            else:
                path.unlink(missing_ok=True)
        shutil.rmtree(CERTS_DIR, ignore_errors=True)
    finally:
        release_lock()


def cmd_status(_: argparse.Namespace) -> None:
    compose('ps', '-a', check=False)
    print(f'lock held by this stand: {LOCK_MARKER.exists()}; lock dir exists: {LOCK_DIR.exists()}')


def cmd_run(args: argparse.Namespace) -> int:
    def _terminate(signum: int, _frame: Any) -> None:
        raise KeyboardInterrupt(f'signal {signum}')

    signal.signal(signal.SIGTERM, _terminate)
    code = 1
    tested = False
    if STAND_FILE.exists():
        log('найден незавершённый стенд — убираю его перед прогоном')
        stale = argparse.Namespace(collect=False, keep_images=True)
        cmd_down(stale)
    try:
        cmd_up(args, cleanup_on_error=False)
        code = cmd_test(args)
        tested = True
    finally:
        # Логи контейнеров уже собраны тестовым шагом; иначе (упал подъём) — собираем здесь.
        args.collect = not tested
        cmd_down(args)
    log('итог: ' + ('OK' if code == 0 else f'ошибки (код {code}: 1 — pytest, 2 — playwright)'))
    return code


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest='command', required=True)
    for name in ('up', 'run'):
        p = sub.add_parser(name)
        p.add_argument('--no-build', action='store_true', help='не пересобирать образы')
    for name in ('test', 'run'):
        p = sub.choices[name] if name in sub.choices else sub.add_parser(name)
        p.add_argument('--suite', choices=('all', 'bot', 'ui'), default='all')
        p.add_argument('--pytest-args', nargs=argparse.REMAINDER, default=None)
        p.add_argument('--playwright-args', nargs='*', default=None)
    for name in ('down', 'run'):
        p = sub.choices[name] if name in sub.choices else sub.add_parser(name)
        p.add_argument('--keep-images', action='store_true', help='не удалять собранные образы')
        p.set_defaults(collect=True)
    sub.add_parser('status')
    args = parser.parse_args()
    handlers = {'up': cmd_up, 'test': cmd_test, 'down': cmd_down, 'run': cmd_run, 'status': cmd_status}
    try:
        result = handlers[args.command](args)
    except KeyboardInterrupt:
        log('прервано')
        return 130
    return int(result or 0)


if __name__ == '__main__':
    sys.exit(main())
