"""Keep seller identity separate from VPN clients and account/payment status."""
import re
from urllib.parse import urlsplit


# Subscription links: sub.slig.my since 23.11.2026, connect.sligvpn.ru before.
_SERVICE_HOSTS = {'slig.app', 'web.slig.app', 'sligvpn.ru', 'connect.sligvpn.ru', 'sub.slig.my'}
_SERVICE_BOTS = {'sligvpn_bot', 'sligapp', 'strelka_vpn_bot'}
# Our payment gateway shows its own seller names on receipts; the list is not complete.
_GATEWAY_NAME = re.compile(r'strelka|стрелк|максим', re.IGNORECASE)
_CLIENT_NAME = re.compile(r'^(?:happ|incy|v2raytun|v2rayng|v2rayn|shadowrocket|streisand|v2box)$', re.IGNORECASE)
_PAYMENT_REPORT = re.compile(r'оплатил|заплатил|проплат|списал|чек|не зачис|не продл', re.IGNORECASE)


def classify_service_source(name: str, url: str, location: str, owned_hosts=()) -> dict:
    if location in {'client', 'advertisement'}:
        return {'status': 'irrelevant', 'location': location}
    name = name.strip()[:120]
    own_name = bool(re.search(r'(?<![\w])slig\s*vpn(?![\w])|(?<![\w])slig\.?app(?![\w.])', name, re.IGNORECASE)
                    or _GATEWAY_NAME.search(name))
    host, bot = '', ''
    try:
        if url.startswith('@'):
            url = 'https://t.me/' + url[1:]
        parsed = urlsplit(url if '://' in url else 'https://' + url)
        if parsed.scheme.lower() == 'https' and not parsed.username and not parsed.password:
            host = (parsed.hostname or '').lower().rstrip('.')
            if host == 't.me':
                bot = parsed.path.strip('/').casefold()
    except ValueError:
        pass
    own_url = bool(host) and (
        (host != 't.me' and host in _SERVICE_HOSTS | set(owned_hosts))
        or (host == 't.me' and bot in _SERVICE_BOTS)
    )
    other_name = bool(name) and not own_name and not _CLIENT_NAME.fullmatch(name)
    other_vpn = other_name and bool(re.search(r'vpn|впн', name, re.IGNORECASE))
    seller_location = location in {'payment_confirmation', 'merchant', 'seller_chat', 'catalog'}
    status = 'unknown'
    if seller_location:
        if (own_name and host and not own_url) or (own_url and other_name):
            status = 'conflict'
        elif own_url or (own_name and not host):
            status = 'ours'
        elif other_vpn and host and location not in {'payment_confirmation', 'merchant'}:
            # A receipt may carry any gateway name: only the client's own words make the seller foreign.
            status = 'foreign'
    # Persist/display only the host, never a personal subscription token or query.
    return {'status': status, 'seller_name': name, 'host': host, 'location': location}


def official_service_reference(text: str) -> dict | None:
    match = re.search(r'(?<![\w/])@?(?:sligapp|sligvpn_bot|strelka_vpn_bot)(?![\w])|https://t\.me/(?:sligapp|sligvpn_bot|strelka_vpn_bot)(?![\w/])'
                      r'|(?<![\w.@/])(?:https://)?(?:web\.)?slig\.app(?![\w.-])', text, re.IGNORECASE)
    if match:
        value = match.group()
        if not value.startswith(('@', 'http')) and '.' not in value:
            value = '@' + value  # «через бота Strelka_vpn_bot»: a bare handle, not a site
        return classify_service_source('', value, 'seller_chat')
    return None


def tariff_question(question: str, history: list) -> bool:
    def pricing(text):
        return bool((re.search(r'сколько\s+(?:\w+\s+)?сто(?:ит|ят|ить)\b|поч[её]м\b', text, re.IGNORECASE)
                     or (re.search(r'тариф|пакет|цен|стоим|руб|₽|\d+\s*р\b', text, re.IGNORECASE)
                         and re.search(r'устройств|сколько|за одно|за вс[её]|за 5|что входит|включ|стоит|стоим|цен', text, re.IGNORECASE)))
                    and not _PAYMENT_REPORT.search(text))
    if pricing(question):
        return True
    if official_service_reference(question) and not _PAYMENT_REPORT.search(question):
        return any(pricing(item.content or '') for item in history[-6:] if item.role == 'user')
    return False


def renewal_request(question: str) -> bool:
    """A plain wish to renew: no claim that a payment was made or that the renewal failed.

    Only the wish forms count; «продлится», «продлилась», «продлили» ask about a result, not for a renewal.
    «Мне не нужно продлить, мне нужно перенести» and «отключите продление» are not a wish to renew either.
    """
    return bool(re.search(r'\bпродл(?:ить|ите|ю|им|ение|ения|ении)\b', question, re.IGNORECASE)) and not re.search(
        r'оплатил|оплачен|заплат|проплат|списал|деньги|чек|выписк|не\s+продл|не\s+добав|не\s+зачисл|автопродл'
        r'|не\s+(?:проход|получа|выход|могу|удаётся|удается)|ошибк|отклон|недействит'
        r'|не\s+(?:нужн\w*|надо|хочу|буду|собираюсь|планирую)\s+(?:\w+\s+)?продл'
        r'|отмен|отключ|выключ|убер|убра|отказ|отпис|перен[её]с|перенос',
        question, re.IGNORECASE,
    )


def renewal_navigation_request(question: str) -> bool:
    return bool(re.search(r'\bкак\s+(?:мне\s+|теперь\s+)?(?:самостоятельно\s+)?продл', question, re.IGNORECASE))


def renewal_payment_request(question: str, history: list, pending: bool = False) -> bool:
    text = question.casefold()
    previous = ' '.join(item.content or '' for item in history[-8:] if item.role == 'user').casefold()
    paid = r'оплатил|проплат|оплачен|оплачена|заплат|плат[её]ж.*(?:прош|произвед)|оплат\w*\s+(?:за|на)'
    renewal = r'продл|добав\w*|прибав\w*|зачисл\w*.*(?:дн|месяц)|к\s+(?:ней|нему|текущей|имеющейся)'
    if renewal_navigation_request(question) and not re.search(paid, text):
        return False
    return bool((re.search(paid, text) and re.search(renewal, text)) or
                ((pending or re.search(paid, previous)) and re.search(renewal, text)))


def renewal_verification_answer(source: dict | None, state: dict) -> tuple[str, bool]:
    status = (source or {}).get('status', 'unknown')
    if status == 'foreign':
        return (
            ('На подтверждении оплаты указан другой VPN-сервис. Оплата другого сервиса не продлевает подписку SligVPN. '
             'По этой операции обратитесь к продавцу, указанному в подтверждении. '
             'Если отдельно оплачивали SligVPN, сообщите об этой операции — проверим её.'), False,
        )
    if status != 'ours' and (source or {}).get('location') in {'payment_confirmation', 'merchant'}:
        # The receipt is already here: an unfamiliar seller name is for the team to check, not a reason to ask again.
        return 'Передаю чек команде: проверим оплату и срок подписки, подождите, пожалуйста.', True
    if status != 'ours':
        return (
            ('Проверим оплату. Подскажите, где вы оплачивали: в нашем боте (@SligVPN_bot или @SligApp) '
             'или на сайте web.slig.app? Если в другом боте — пришлите его @username.'), False,
        )
    if state.get('receipt_reported') or all(state.get(k) for k in ('payment_amount', 'payment_time', 'payment_operation_id')):
        return 'Передаю обращение команде: проверим оплату и срок подписки.', True
    return (('Чтобы проверить, добавилась ли оплата к подписке, пришлите чек этой операции: сумма, время и номер платежа. '
             'Данные карты можно скрыть. Повторно оплачивать не нужно.'), False)
