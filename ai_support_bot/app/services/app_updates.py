"""Deterministic client downloads, separate from subscription and billing rules."""
import re


_INCY_PLAY = 'https://play.google.com/store/apps/details?id=llc.itdev.incy'
_INCY_APK = ('Проверенной ссылки на APK Incy нет. Обновите Incy через Google Play: '
             + _INCY_PLAY)


# Approved targets in support_policy; never construct a URL from dialogue text.
_DOWNLOADS = {
    'Incy': {
        'Android': 'Google Play: ' + _INCY_PLAY,
        'iOS': 'App Store (США): https://apps.apple.com/us/app/incy/id6756943388',
        'Windows': 'https://github.com/INCY-DEV/incy-platforms/releases/latest/download/incy-windows-setup.exe',
        'macOS': ('Apple Silicon: https://github.com/INCY-DEV/incy-platforms/releases/latest/download/incy-macos-arm64.dmg\n'
                  'Intel: https://github.com/INCY-DEV/incy-platforms/releases/latest/download/incy-macos-intel.dmg'),
    },
    'Happ': {
        'Android': 'APK: https://github.com/Happ-proxy/happ-android/releases/latest/download/Happ.apk',
        'iOS': 'App Store (США): https://apps.apple.com/us/app/happ-proxy-utility/id6504287215',
        'Windows': 'https://github.com/Happ-proxy/happ-desktop/releases/latest/download/setup-Happ.x64.exe',
        'macOS': 'https://github.com/Happ-proxy/happ-desktop/releases/latest/download/Happ.macOS.universal.dmg',
    },
}
_APK = r'\b(?:apk|апк|арк)\b'
_CLIENTS = {'Incy': r'\b(?:incy|инси|инци)\b', 'Happ': r'\b(?:happ|х[аэ]пп?)[аеу]?\b'}
_SYSTEMS = {
    'Android': _APK + r'|андроид|android|google\s*(?:play|tv)|плей маркет',
    'iOS': r'айфон|айпад|iphone|ipad|\bios\b|app\s*store',
    'Windows': r'windows|виндов|винд[аеуы]|\bwin\d*\b',
    'macOS': r'\bmac(?:os|book)?\b|макбук|макос',
}
_RENEW = re.compile(r'продл|оплат|платеж|платёж|тариф|баланс|срок|на (?:\d+ )?(?:месяц|год)|дат[ауые]\b')
_REFRESH = re.compile(r'подписк|профил|конфиг|ключ|сервер|адрес|домен|subscription|обнов\w* (?:\w+ )?ссылк')
_APP = re.compile(r'приложени|клиент|приложух|верси|' + _APK)
_ACTION = re.compile(_APK + r'|обнов|скача|установить|апдейт|update|(?:нов|последн|актуальн)\w* верси')
_SHORT = re.compile(r'(?:(?:а|и) )?(?:как |где )?(?:его |ее |это )?обновить(?: его| ее| это)?[?!.]*')


def _text(value: str) -> str:
    return ' '.join(re.sub(r'\S+://\S+', '', value or '').casefold().split())


def _matches(text, patterns):
    return {name for name, pattern in patterns.items() if re.search(pattern, text)}


def app_update_answer(question: str, history=()) -> str | None:
    """Return a direct apps answer, or leave refresh, renewal and unrelated turns alone."""
    text = _text(question)
    if not text or _RENEW.search(text) or _REFRESH.search(text):
        return None
    if re.search(r'после обнов|\bобновил[аи]?\b|shadowrocket|v2ray|streisand|hiddify', text):
        return None
    clients = _matches(text, _CLIENTS)
    systems = _matches(text, _SYSTEMS)
    short = _SHORT.fullmatch(text) or re.fullmatch(r'(?:как )?обновить до \d+(?:\.\d+)+[?!.]*', text)
    action = _ACTION.search(text)
    link = re.fullmatch(r'(?:(?:а|дайте|пришлите|можно|скиньте) )*ссылк[ау][?!.]*', text)
    if not action and not link and (not (clients or systems) or len(text.split()) > 4 or 'не ' in text):
        return None
    if action and not (short or clients or _APP.search(text) or 'ссылк' in text):
        return None

    # Answers can themselves contain the wrong client (#951). Only inherit user choices.
    apk = re.search(_APK, text)
    previous_request = False
    for item in reversed(history[-6:]):
        if item.role != 'user':
            continue
        previous = _text(item.content)
        if _RENEW.search(previous) or _REFRESH.search(previous) or 'другой вопрос' in previous:
            if short and not clients:
                return None
            break
        clients = clients or _matches(previous, _CLIENTS)
        if not systems:
            systems = _matches(previous, _SYSTEMS)
            apk = re.search(_APK, previous)
        if _ACTION.search(previous) and (_APP.search(previous) or _matches(previous, _CLIENTS)):
            previous_request = True
        if clients and systems and (action or previous_request):
            break
    if not action and not previous_request:
        return None
    if short and not clients and not previous_request:
        return 'Что хотите обновить: приложение, список серверов в нём или срок подписки?'
    if len(clients) != 1:
        return 'Какое приложение хотите обновить — Incy или Happ?'
    client = clients.pop()
    if len(systems) != 1:
        return f'На каком устройстве хотите обновить {client}?'
    if client == 'Incy' and apk:
        return _INCY_APK
    system = systems.pop()
    return f'Последняя версия {client} для {system}:\n{_DOWNLOADS[client][system]}'
