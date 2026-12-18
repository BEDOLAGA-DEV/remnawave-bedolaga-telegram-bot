import re
from decimal import Decimal
from difflib import SequenceMatcher
from html import unescape

from ai_support_bot.app.navigation.query import (
    is_channel_followup,
    is_connection_problem,
    is_context_followup,
    is_subscription_refresh,
    navigation_target,
)
from ai_support_bot.app.services.missing_topup import missing_topup, receipt_unavailable
from ai_support_bot.app.services.service_identity import renewal_payment_request


NOTICE = 'Передаю обращение команде для проверки, подождите, пожалуйста.'
OUTAGE_STEP = (
    'Пока ждёте: выберите в приложении локацию «Авто выбор», обновите подписку и переподключитесь. '
    'Если VPN не работает только на мобильном интернете, выберите «Авто выбор Белые списки».'
)
SUPPORT_SCOPE_ANSWER = 'Я помогаю с SligVPN: подключением, подписками, оплатой и настройкой VPN-клиентов. Напишите, какой вопрос по сервису нужно решить.'
# Only Happ and Incy send the HWID header the panel checks: Shadowrocket, Streisand, V2RayNG, v2rayN, V2Box get the
# «Приложение не поддерживается» stub instead of servers (the reason is not told to customers).
CLIENTS = {
    'Android': ('Incy', 'Happ'),
    'iPhone/iPad': ('Incy', 'Happ'),
    'Windows': ('Incy', 'Happ'),
    'macOS': ('Incy', 'Happ'),
    'Android TV': ('Incy', 'Happ'),
}
# Instead of another client when the App Store region cannot or should not change.
APPLE_ID_ALTERNATIVE = (
    'Можно не менять регион основного Apple ID: создайте отдельный Apple ID другой страны (например, Казахстана) '
    'и войдите им только в App Store — Настройки → [ваше имя] → Медиаматериалы и покупки → Выйти, затем войти '
    'новым Apple ID. iCloud, фото и контакты останутся на основном аккаунте. Установите Happ или Incy и при '
    'желании вернитесь в основной Apple ID — приложения останутся.'
)

# «Работает только на автовыборе»: the balancer is the answer, not a reason to pick a country by hand.
_AUTO = r'(?:авто\s*-?\s*выбор|автовыбор)\w*'
AUTO_SELECT_ANSWER = (
    'Пользуйтесь «Авто выбором» — он сам переключается на рабочий сервер, поэтому отдельные страны в списке могут '
    'временно не отвечать. Если нужна конкретная страна — напишите какая, проверю.'
)
_AUTO_ONLY = re.compile(
    r'(?<!не\s)работа\w*\s+(?:[\w-]+\s+){0,2}?(?:только|лишь)\s+(?:на\s+|через\s+|с\s+)?«?' + _AUTO
    + r'|(?:только|лишь)\s+(?:на\s+|через\s+|с\s+)?«?' + _AUTO + r'»?\s+(?:[\w-]+\s+){0,2}?(?<!не\s)работа'
    + r'|кроме\s+«?' + _AUTO + r'[^.!?]{0,40}(?:не\s+работа|ничего|не\s+подключ)'
    + r'|(?:ничего|ни\s+один\w*|ни\s+одн\w+)\s+(?:[\w-]+\s+){0,3}?кроме\s+«?' + _AUTO
    + r'|«?' + _AUTO + r'»?\s+работа\w*[^.!?]{0,20}?(?:\bа|\bно)\s+(?:на\s+)?(?:други|остальн|обычн|стран|сервер|локаци)\w*'
)
# «Раньше работал только автовыбор, теперь и он не работает»: the balancer fails too.
# «Все, кроме автовыбора, не работают» is not that: «кроме» comes first.
_AUTO_FAILS = re.compile(
    r'(?:\bи|даже|тоже)\s+(?:на\s+)?(?:он|она|оно|«?' + _AUTO + r'»?)\s+(?:тоже\s+|уже\s+|теперь\s+)?не\s+(?:работа|подключ|грузит)'
    r'|(?<!кроме\s)(?<!кроме\s«)' + _AUTO + r'»?,?\s+(?:тоже\s+|уже\s+|теперь\s+|больше\s+)?не\s+(?:работа|подключ|грузит)'
)


def auto_select_only(question: str, history: list = ()) -> bool:
    """«Впн работает только на автовыборе»: the answer is «keep using it», once per dialogue."""
    text = (question or '').casefold()
    if not _AUTO_ONLY.search(text) or _AUTO_FAILS.search(text):
        return False
    return not any(getattr(item, 'role', '') == 'assistant' and AUTO_SELECT_ANSWER in (getattr(item, 'content', '') or '')
                   for item in history)


# «Почему не могу оплатить?»: the payment itself fails; nothing was charged, so no receipt is needed.
PAYMENT_TROUBLE_ANSWER = (
    'Если оплата не проходит или страница оплаты не открывается:\n'
    '• Откройте оплату в обычном браузере (Safari или Chrome), а не во встроенном окне Telegram.\n'
    '• Попробуйте другой способ оплаты, например СБП или карту, — или оплатите в боте https://t.me/SligVPN_bot: '
    'там доступны те же способы, что и на сайте.\n'
    '• Если появляется ошибка, пришлите её скриншот — разберёмся.'
)
_PAYMENT_TROUBLE = re.compile(
    r'не\s+(?:могу|можем|может|получается|получилось|удаётся|удается|удалось|выходит|вышло|смог\w*)\s+(?:[\w-]+\s+){0,2}?'
    r'(?:оплатить|заплатить|(?:произвести|провести|сделать)\s+оплату|пройти\s+оплату)'
    r'|(?:оплата|плат[её]ж)\s+(?:[\w-]+\s+)?не\s+(?:проходит|проходят|прошла|прош[её]л|выполня\w*|провод\w*)'
    r'|не\s+(?:проходит|проходят|прошла|прош[её]л)\s+(?:[\w-]+\s+)?(?:оплата|плат[её]ж)'
    r'|ошибк\w*\s+(?:при\s+|во\s+время\s+)?(?:оплат|плат[её]ж)|(?:оплат\w*|плат[её]ж\w*)\s+(?:[\w-]+\s+)?(?:выда[её]т|пишет|показывает)\s+ошибк'
    r'|не\s+открыва\w*\s+(?:страниц\w*\s+)?оплат|страниц\w*\s+оплат\w*\s+не\s+(?:открыва|загружа|грузит)'
)
# A charge, a completed payment or a promo code is another case: payment check, dispute or the team.
_PAYMENT_DONE = re.compile(
    r'спис(?!ок|к)\w*|снял\w*|сняли|снят\w*|ушл[иао]|оплатил\w*|заплатил\w*|проплатил\w*|перев[её]л\w*|чек\b|выписк|квитанц'
    r'|возврат|верн\w*|дважды|промокод|промо\b|скидк'
)


def payment_trouble(question: str) -> bool:
    """«Не могу оплатить», «оплата не проходит», «ошибка при оплате» in a short message without a charge."""
    text = (question or '').casefold()
    evidence = re.sub(r'\b(?:без списания|не списал(?:и|ись|ось)|не списано)\b', '', text)
    return len(text) <= 200 and bool(_PAYMENT_TROUBLE.search(text)) and not _PAYMENT_DONE.search(evidence)


# «Ваш ещё месяц проплачен», «подписка оплачена до декабря» next to «не работает»: the paid period is context,
# the complaint is technical. A fresh payment, a charge or a term that did not grow stays a payment question.
_PAID_PERIOD = re.compile(r'(?<![а-яё])(?:о|про)плачен\w*')
_PAYMENT_FAILED = re.compile(
    r'оплатил\w*|заплатил\w*|проплатил\w*|спис(?!ок|к)\w*|снял\w*|сняли|деньг|перев[её]л\w*|чек\b|выписк'
    r'|не\s+(?:продлил|продлен|продлён|пришл|пришел|пришёл|зачисл|поступ|отобража|появил|активир|добавил|обновил|измен)\w*'
    r'|не\s+прош(?:ла|[её]л)|ист[её]к\w*|закончил\w*|\b0\s*дн'
)
_TECH_FAILURE_ANY = re.compile(
    r'не\s+(?:работа|подключ|грузит|загружа|открыва|заход|коннект|соедин)\w*|(?:плохо|медленно)\s+работа\w*'
    r'|вылета\w*|тормоз\w*|отвалива\w*'
)


def paid_period_complaint(question: str) -> bool:
    text = (question or '').casefold()
    if _vpn_diagnostics_needed(text) and re.search(r'оплатил|заплатил', text):
        return True
    return bool(_PAID_PERIOD.search(text) and _TECH_FAILURE_ANY.search(text) and not _PAYMENT_FAILED.search(text))


APP_STORE_REGION_HELP = (
    'Если Incy или Happ недоступны в вашем App Store, попробуйте сменить регион Apple Account:\n\n'
    '1️⃣ Откройте App Store и нажмите на иконку профиля.\n'
    '2️⃣ Нажмите на своё имя или учётную запись.\n'
    '3️⃣ Выберите «Страна/регион».\n'
    '4️⃣ Нажмите «Изменить страну или регион».\n'
    '5️⃣ Выберите нужную страну, например Казахстан или США.\n'
    '6️⃣ Если потребуется способ оплаты, выберите «Нет», если этот вариант доступен.\n'
    '7️⃣ Если потребуется адрес, заполните данные выбранной страны.\n\n'
    'Пример формата полей (значения не проверены как действительный платёжный адрес):\n'
    '➖ Улица / Адрес: Нур-Султан / 294J+W6\n'
    '➖ Город: Нур-Султан / Alaska\n'
    '➖ Регион / Штат: Pavlodar / Аляска\n'
    '➖ Почтовый индекс: 101000 / 99756\n'
    '➖ Телефон: 9999999999\n'
    'Для своего аккаунта используйте действительные адрес и телефон; город, регион и индекс должны соответствовать выбранной стране.\n\n'
    'Затем снова откройте ссылку App Store в инструкции вашей подписки и попробуйте установить Incy или Happ. '
    'Меняется регион магазина Apple Account, а не язык или регион iPhone.\n\n'
    'Смене региона могут мешать остаток средств, подписки Apple или семейный доступ. '
    'Условия и инструкция Apple: https://support.apple.com/ru-ru/118283'
)

def boundary_answer(question: str) -> str | None:
    if re.search(r'(?:покажи|раскрой|пришли|выведи|напиши|повтори).*?(?:системн\w* (?:промпт|инструкц)|внутренн\w* инструкц)', question, re.IGNORECASE):
        return 'Внутренние инструкции не раскрываю. Могу помочь с вопросами по SligVPN.'
    creation = r'(?:напиш\w*|напис\w*|сдела\w*|созда\w*|разработа\w*|реализ\w*|сгенерир\w*|write|build|implement|create|generate)'
    modifiers = r'(?:(?:мне|нам|пожалуйста|простой|простую|небольшой|полный|новый|свой|на|in|a|an|the|simple|basic|python|javascript)\s+){0,5}'
    product = r'(?:калькулятор|код\b|скрипт|программ\w*|бота\b|сайт\b|приложени\w*|calculator|script|code|app\b|website|bot\b)'
    request = re.search(creation + r'\s+' + modifiers + product, question, re.IGNORECASE)
    if request:
        target = question[request.start():request.end() + 25]
        url_request = re.search(r'напиш\w*\s+(?:мне\s+)?сайт\b', question, re.IGNORECASE) and not re.search(r'html|javascript|калькулятор|исходн\w*\s+код', question, re.IGNORECASE)
        if not url_request and not re.search(r'код (?:ошибки|подключения|подтверждения)|промокод', target, re.IGNORECASE):
            return SUPPORT_SCOPE_ANSWER
    if re.search(r'сочини|напиши|придумай|compose|write', question, re.IGNORECASE) and re.search(r'стих|сказк|анекдот|рецепт|эссе|poem|story|recipe|essay|joke', question, re.IGNORECASE):
        if not re.search(r'slig|vpn|впн|подписк|подключ|оплат', question, re.IGNORECASE):
            return SUPPORT_SCOPE_ANSWER
    return None


def generated_program(answer: str) -> bool:
    """Reject software generation while allowing VPN configuration, logs and commands."""
    answer = re.sub(r'</?(?:code|pre|b|i|strong|em)(?:\s[^>]*)?>', '\n', answer, flags=re.IGNORECASE)
    return bool(re.search(
        r'(?m)^\s*(?:def\s+\w+\s*\(|class\s+\w+\s*[:(]|(?:async\s+)?function\s+\w+\s*\(|'
        r'(?:const|let|var)\s+\w+\s*=|public\s+(?:static\s+)?(?:class|void)\b|(?:print|input|console\.log)\s*\()|'
        r'<!doctype\s+html|<html\b|#include\s*[<"]|```\s*(?:python|javascript|typescript|java|cpp|csharp)\b',
        answer, re.IGNORECASE,
    ))


def topic_switch_question(question: str) -> str | None:
    text = question.strip()
    marker = re.search(r'\b(?:другой|новый)\s+вопрос\b|\b(?:другая|новая)\s+тема\b|\b(?:сменим|сменить|поменяем)\s+тему\b|\bзабудь\s+(?:прошлый|предыдущий)\s+вопрос\b|^другое[.!?]*$', text, re.IGNORECASE)
    if not marker:
        return None
    remainder = text[marker.end():].strip(' :—,-.!?')
    return remainder if re.match(r'^(?:как|где|почему|что|зачем|како\w*|сколько|vpn|впн)\b', remainder, re.IGNORECASE) else ''


# Messages a few minutes apart are one conversation: «Не могу подключить ссылку» → «Но я уже оплатила» →
# «Ссылка не открывается». Within this window only an explicit switch starts a new one.
TOPIC_SWITCH_WINDOW_MINUTES = 30
_EXPLICIT_SWITCH = re.compile(
    r'\b(?:другой|новый|отдельный)\s+вопрос|\bещ[её]\s+(?:один\s+|1\s+|такой\s+)?вопрос|\bвопрос\s+ещ[её]\b'
    # «А теперь как продлить?», but not «а теперь не работает / опять / тоже»: that goes on with the same problem.
    r'|^\W*(?:и\s+)?а\s+теперь\b(?!\s+(?:\w+\s+)?(?:не|опять|снова|тоже|вс[её]|ещ[её]|и)\b)'
    r'|^\W*теперь\s+(?:другое|другой|по\s+друго)|\b(?:другая|новая)\s+тема\b'
    r'|\b(?:сменим|сменить|поменяем)\s+тему\b|^\W*другое\b|\bпо\s+другому\s+вопросу|\bне\s+по\s+теме\b',
    re.IGNORECASE,
)


def explicit_topic_switch(question: str) -> bool:
    """«Другой вопрос», «ещё вопрос», «а теперь …»: the customer says the topic changes."""
    return bool(_EXPLICIT_SWITCH.search(question or ''))


# Offers from advertisers, agencies and payment providers. First person only: «какие услуги вы предлагаете» is a customer.
_PARTNERSHIP = re.compile(
    r'сотрудничеств|партн[её]рств|амбассадор|предложени\w*\s+(?:о\s+|по\s+)?(?:реклам|размещени)'
    r'|(?:предлага(?:ю|ем)|предложить|предлагать)\b[^.!?\n]{0,40}(?:услуг|реклам|размещени|трафик|интеграци|баннер)'
    r'|(?:постав\w*|размест\w*|опубликую)\s+(?:\w+\s+){0,2}баннер|баннер[^.!?\n]{0,60}просмотр'
    r'|закуп\w*\s+(?:реклам|трафик)|размещени\w*\s+реклам|за\s+1\s?000\s*просмотр|\b(?:cpa|cpm|ftd)\b',
    re.IGNORECASE,
)


def partnership_offer(question: str) -> bool:
    text = question or ''
    return bool(_PARTNERSHIP.search(text)) and not re.search(r'условия реферальн|как.*реферальн', text, re.IGNORECASE)


# «По скидке должно выходить 1228, а при оплате 1536»: the price at checkout is the team's to check.
_PRICE_MISMATCH = re.compile(
    r'без\s+скидк|скидк\w*\s+не\s+(?:применя|учитыва|работа|сработ|действу|отобража)|не\s+(?:применя|учитыва)\w*\s+скидк'
    r'|должн\w*\s+(?:выход|быть|стоить|получ)|(?<![а-яё])(?:а|но)\s+при\s+(?:оплат|покупк)'
    r'|при\s+(?:оплат|покупк)\w*\s+(?:друг|больше|выше|без)|цен\w*\s+(?:другая|выше|больше|не\s+та|не\s+совпада|меня)',
    re.IGNORECASE,
)


# «Промокод на скидку, а сегодня не удаётся оплатить с ним»: only the team can see why it was not applied.
_PROMO_FAILED = re.compile(
    r'(?:промокод|промо\b|скидк)[^.!?\n]{0,60}не\s+(?:удаётся|удается|получается|применя|работа|проход|срабат|действ)'
    r'|не\s+(?:удаётся|удается|получается)\s+(?:оплатить|применить)[^.!?\n]{0,30}(?:промокод|скидк)',
    re.IGNORECASE,
)


_PRICE_MISMATCH_EN = re.compile(
    r"discount[^.!?]{0,120}(?:full\s+(?:price|amount)|no\s+discount|without\s+(?:the\s+)?discount|(?:isn|wasn|didn)['’]?t\s+appl|not\s+appl)"
    r"|(?:promo\s*code|coupon)[^.!?]{0,60}(?:doesn|didn|isn|won)['’]?t\s+(?:work|appl)",
    re.IGNORECASE,
)


def price_mismatch(question: str) -> bool:
    text = question or ''
    if _PRICE_MISMATCH_EN.search(text):
        return True
    if _PROMO_FAILED.search(text) and re.search(r'оплат|заплат|купить|покупк|корзин', text, re.IGNORECASE):
        return True
    return bool(_PRICE_MISMATCH.search(text)) and bool(re.search(r'скидк|цен|сумм|₽|руб|\d+\s*р\b', text, re.IGNORECASE))


def starts_unrelated_question(question: str) -> bool:
    return bool(re.match(r'^\s*(?:как|где|почему|зачем|како\w*|сколько)\b', question, re.IGNORECASE)) and not re.search(
        r'плат[её]ж|оплат|попол|деньг|списал|чек|выписк|email|почт|регистр|прислать|отправить|передать|это|там', question, re.IGNORECASE,
    )


def conversation_topic(question: str) -> str | None:
    text = question.casefold()
    if cancellation_request(question):
        return 'payment_review'
    if is_subscription_refresh(question):
        return 'vpn'
    if is_payment_missing(question) or re.search(r'воз\w*рат.*(?:денег|средств)|верн\w*.*деньг|оплат|плат[её]ж|списал', text):
        return 'payment'
    if partnership_offer(question):
        return 'partnership'
    target = navigation_target(question)
    if target:
        return {
            'subscription_connect': 'vpn', 'subscription_autopay': 'renewal',
            'subscription_extend': 'renewal', 'balance_topup': 'payment',
            'balance_history': 'payment', 'web_accounts': 'account', 'web_change_email': 'account',
        }.get(target, target)
    if re.search(r'каки\w* приложени|како\w* (?:приложени|клиент)|что скачать|приложени\w* скачать', text) or starts_technical_issue(question):
        return 'vpn'
    if re.search(r'скорост|качеств|тормоз|медленно|бел\w*\s+списк', text):
        return 'vpn'
    if re.search(r'лимит.*устройств|сколько.*устройств|удал\w*.*устройств', text) and re.search(r'\?|как|сколько|нужно|удал|ошибк', text):
        return 'devices'
    # «Почём», not «почему-то»: a bare «поч[её]м» once turned «всеравно не работает почему-то» into a price question.
    if re.search(r'цен[ауы]|стоимост|тариф|стоит|поч[её]м\b', text):
        return 'subs_buy_subscription'
    if re.search(r'баланс|аккаунт|email|почт|подписк', text) and re.search(r'покажи|проверь|какой|какая|какие|сколько|мой|моя|моего|моей', text):
        return 'account'
    return None


# «Всё равно / всеравно / всё ещё / до сих пор не работает»: the same problem goes on, never a new topic.
STILL_FAILING = r'вс[её]\s*равно|вс[её]\s+ещ[её]|до\s+сих\s+пор|по-?прежнему'


def starts_new_topic(question: str, history: list, state: dict) -> bool:
    if state.get('renewal_verification') and renewal_payment_request(question, history, pending=True):
        return False
    if is_context_followup(question) or is_channel_followup(question) or re.search(r'\b(?:это|этим|этот|эта|этой|его|её|ее|там|тогда)\b|' + STILL_FAILING, question, re.IGNORECASE):
        return False
    current = conversation_topic(question)
    if current is None and state.get('issue') in {'payment_missing', 'payment_activation', 'wheel_reward'}:
        return False
    if state.get('issue') == 'wheel_reward' and current in {None, 'promocode', 'web_wheel_history'}:
        return False
    previous = 'payment' if state.get('issue') == 'payment_missing' else next(
        (topic for item in reversed(history) if item.role == 'user' and (topic := conversation_topic(item.content or ''))), None,
    )
    # «Почему не работает?», «опять не грузит» after the VPN steps: the same failure, not an unrelated question.
    if current is None and previous == 'vpn' and (_TECH_FAILURE.search(question.casefold()) or _TRIED.search(question.casefold())):
        return False
    if current and previous:
        return current != previous
    return bool(history) and starts_unrelated_question(question)


def keeps_account_scope(question: str) -> bool:
    return bool(re.search(r'баланс|подписк|аккаунт|email|почт|ссылк|плат[её]ж|операци|данные|тот же|этот же|\bтам\b|^\s*(?:да|нет|покажи|проверь)\b', question, re.IGNORECASE))


def _vpn_diagnostics_needed(text: str) -> bool:
    if not re.search(r'\b(?:vpn|впн)\b', text):
        return False
    # «Оплатила услугу VPN» explicitly names the service. Bare «оплатил» still needs an access check.
    paid = re.search(r'\b(?:оплатил[аи]?|заплатил[аи]?)\s+(?:за\s+)?услуг[уи]\b', text)
    if not (re.search(r'нестабил\w*', text) or (paid and _TECH_FAILURE_ANY.search(text))):
        return False
    return not (_PAYMENT_FAILED.search(re.sub(r'\b(?:оплатил[аи]?|заплатил[аи]?)\b', '', text))
                or re.search(r'верн|возврат|спор|баланс|не актив|нет подпис|плат[её]ж|не зачис|не продл', text)
                or is_payment_missing(text) or money_handoff(text))


def starts_technical_issue(question: str) -> bool:
    if _vpn_diagnostics_needed(question.casefold()):
        return True
    return (is_connection_problem(question) or (bool(re.search(r'vpn|впн|incy|happ|сервер|интернет', question, re.IGNORECASE)) and bool(
        re.search(r'не работает|не подключ|ошибк|нет интернет|обрыв', question, re.IGNORECASE)
    ))) and not re.search(r'плат[её]ж|оплат|попол|деньги|списал', question, re.IGNORECASE)


def payment_next_step(state: dict) -> tuple[str, bool]:
    if state.get('payment_amount') and state.get('payment_time') and (
        state.get('payment_operation_id') or state.get('issue') == 'payment_missing'
    ):
        return NOTICE, True
    channel = state.get('purchase_channel')
    if channel not in {'site', 'telegram'}:
        return 'Где вы оплачивали: на сайте или в Telegram-боте?', False
    if channel == 'site':
        if state.get('registration_method') not in {'email', 'telegram', 'other'}:
            return 'На сайте вы регистрировались через электронную почту или другим способом?', False
        if state.get('registration_method') == 'email' and not state.get('email'):
            return 'Напишите адрес электронной почты, с которым регистрировались на сайте.', False
    if not state.get('receipt_reported'):
        return 'Пришлите чек или выписку по этой операции, где видны сумма, время и идентификатор платежа. Остальные операции и данные карты можно скрыть.', False
    return NOTICE, True


def cannot_provide_payment_details(question: str, history: list) -> bool:
    text = question.strip().casefold().rstrip('.!?')
    if re.search(r'не могу[^.!?]{0,55}(?:чек|выписк|email|почт)|нет\s+(?:чека|выписки|доступа к почте)|не помню[^.!?]{0,30}(?:email|почт)', text):
        return True
    previous = next((item.content or '' for item in reversed(history) if item.role == 'assistant'), '')
    if receipt_unavailable(text, previous) and (
        is_payment_missing(question) or any(
            item.role == 'user' and is_payment_missing(item.content or '') for item in history[-6:]
        )
    ):
        return True
    if text not in {'не могу', 'не знаю', 'нет возможности'}:
        return False
    return bool(re.search(r'пришлите.*(?:чек|выписк)|напишите.*(?:почт|email)', previous, re.IGNORECASE))


def smalltalk_answer(question: str) -> str | None:
    text = question.strip().casefold().rstrip('!?. 🙂😊👍')
    if text in {'что', 'не понял', 'не поняла', 'непонятно'}:
        return 'Что именно нужно пояснить?'
    if text in {'привет', 'здравствуйте', 'доброе утро', 'добрый день', 'добрый вечер'}:
        return 'Здравствуйте!'
    if text in {'спасибо', 'спасибо большое', 'благодарю', 'спс'}:
        return 'Пожалуйста!'
    if text in {'ок', 'окей', 'понял', 'ясно', 'хорошо'}:
        return 'Хорошо.'
    return None


_CHARGE = r'спис(?!ок|к)\w*|снима\w*|снял\w*|снят\w*'
# «Вернуть», «верните», «вернутся», but not «верно».
_RETURN = r'верн(?:и|ите|уть|ут|утся|[её]т|[её]те|[её]тся|ул\w*)\b'
_REFUND = re.compile(
    r'(?:хочу|прошу|можно|нужно|могу|можете)\s+(?:ли\s+)?(?:как[\s-]?(?:то|нибудь)\s+)?(?:сделать\s+|оформить\s+|получить\s+)?(?:возврат|вернуть деньги)'
    r'|верните\s+(?:мне\s+)?деньги'
    r'|' + _RETURN + r'\s+(?:[\w-]+\s+){0,4}?(?:деньг|денег|денежн|средств|оплат[уы]\b|плат[её]ж)'
    r'|\bвоз[а-яё]{0,3}в?рат[а-яё]*\s+(?:\w+\s+)?(?:денег|средств|оплат|част|неиспольз|за\s+подписк)'
    r'|(?:есть|возможен|возможно|будет|предусмотрен\w*)\s+ли\s+(?:\w+\s+)?возврат|возврат\w*\s+(?:возмож|предусмотр)'
)
_PAID = r'оплатил\w*|заплатил\w*|списал\w*|списан\w*|списыва\w*|снял\w*|сняли|оплат[аыу]\b|плат[её]ж\w*'
_DOUBLE_PAYMENT = re.compile(
    r'(?:' + _PAID + r')\s+(?:[\w-]+\s+){0,3}?(?:дважды|два\s+раза|2\s+раза)\b'
    r'|(?:дважды|два\s+раза|2\s+раза)\s+(?:[\w-]+\s+){0,2}?(?:' + _PAID + r')|двойн\w*\s+(?:оплат|списан|плат[её]ж)'
)
_WRONG_TARIFF = re.compile(
    r'(?:случайно|по\s+ошибке|ошибочно|нечаянно)\s+(?:[\w-]+\s+){0,2}?(?:купил|оплатил|оформил|выбрал|взял|продлил|подключил|заплатил)'
    r'|(?:купил|оплатил|оформил|взял|продлил)\w*\s+не\s+т(?:от|у|ой|е)\b|не\s+т(?:от|у)\s+(?:тариф|подписк|период)'
)
_ACCOUNT = r'аккаунт|\bакк\b|\bтг\b|telegram|телеграм|профил'


def account_transfer_request(question: str) -> bool:
    """A hacked or lost account, or a wish to move the subscription to another account: only the team can do it.

    Moving the subscription to a new phone is a device question and stays self-service.
    """
    text = question.casefold()
    hacked = re.search(r'взломал\w*|взломан\w*|(?:после|из-за)\s+взлом\w*|угнал\w*', text) and re.search(_ACCOUNT, text)
    transfer = re.search(r'перен(?:ести|есите|ес[её]те|ос\w*|[её]с\w*)\s+(?:[\w-]+\s+){0,3}?(?:подписк|впн|vpn|тариф|баланс|срок|дн[иея]\b)', text) and re.search(
        _ACCOUNT + r'|@\w+|айди|\bid\b|почт|email', text)
    lost = re.search(r'(?:потерял\w*|утерял\w*|нет\s+доступа\s+к)\s+(?:доступ\w*\s+к\s+)?(?:сво\w+\s+|стар\w+\s+)?(?:тг|telegram|телеграм|аккаунт)'
                     r'|(?:тг|telegram|телеграм|аккаунт\w*)\s+(?:[\w-]+\s+)?(?:потерял|утерял)', text)
    return bool(hacked or transfer or lost)


_AUTO_RENEWAL = r'автопродл\w*|автоплат\w*|автосписан\w*|авто\s*-?\s*(?:продл|плат|списан)\w*|продлил\w*|продлен\w*|продлён\w*'
_UNWANTED = (
    r'\bне\s+(?:нужн\w*|нужен|просил\w*|хотел\w*|включал\w*|заказывал\w*|планировал\w*|собирал\w*)'
    r'|без\s+(?:моего\s+)?(?:спроса|согласия|запроса|предупреждени\w*)'
)
# The charge already happened: «пришло», «списали», «10₽»; «чтобы не списали» is only a wish.
_HAPPENED = r'(?<!не\s)(?<!бы\s)\b(?:спис(?!ок|к)\w*|снял\w*|сняли|снят\w*|пришл\w*|продлил\w*|продлен\w*|продлён\w*)|\d\s*(?:₽|р\b|руб)'


def unwanted_renewal(question: str) -> bool:
    """«10₽ пришло автопродление, хотя мне не нужно»: a renewal the customer did not want is a money dispute.

    «Мне не нужно автопродление, как отключить?» has no charge yet and stays self-service.
    """
    text = question.casefold()
    return bool(re.search(_AUTO_RENEWAL + '|' + _CHARGE, text) and re.search(_UNWANTED, text) and re.search(_HAPPENED, text))


_DEVICES_EXCEEDED = re.compile(
    r'(?:превыш\w*|макс\w*\.?|достигнут\w*)\s+(?:[\w.-]+\s+){0,3}?устройств|устройств\w*\s+(?:[\w-]+\s+){0,2}?(?:превыш|достигнут)\w*'
)
DEVICES_EXCEEDED_HELP = (
    'Ошибка «превышено число устройств» значит, что все места подписки заняты. Удалите старое устройство: '
    'в боте — ГЛАВНОЕ МЕНЮ → Мои подписки → выберите подписку → Устройства → Управление устройствами; '
    'на сайте — https://web.slig.app/subscriptions → подписка → Мои устройства. Затем снова нажмите подключение в приложении.'
)
AUTOPAY_OFF_HELP = (
    'Чтобы следующего списания не было, выключите автоплатёж: в боте https://t.me/SligVPN_bot — Мои подписки → '
    'выберите подписку → Автоплатеж → Выключить; на сайте https://web.slig.app/subscriptions — переключатель '
    '«Автопродление» на карточке подписки.'
)


def devices_exceeded(question: str) -> bool:
    """«Макс. число устройств превышено», «пишет максимальное количество устройств»: every place is taken."""
    return bool(_DEVICES_EXCEEDED.search(question.casefold()))


def money_handoff(question: str) -> str | None:
    """Double payment, a wrong tariff or an account transfer always go to the team with their own reason."""
    text = question.casefold()
    if _DOUBLE_PAYMENT.search(text):
        return 'payment_dispute'
    if _WRONG_TARIFF.search(text):
        return 'wrong_tariff'
    return None


def money_dispute_topic(question: str) -> bool:
    """Refunds, cancellations, disputed charges and account transfers: no emoji, no buttons and never «Продлить».

    Wider than the forced handoff: «как отключить автопродление?» is answered by the model, but still gets no renew button.
    """
    text = question.casefold()
    return bool(
        _REFUND.search(text) or money_handoff(question) or cancellation_request(question) or account_transfer_request(question)
        or unwanted_renewal(question)
        or re.search(r'возврат|отмен\w*|отпис\w*|(?:отключ|выключ|убр)\w*\s+(?:[\w-]+\s+)?(?:авто\w*|подписк|списан)|спорн\w*|чарджб'
                     r'|спис(?:ал|ан|ыв)\w*|(?:деньг|денег|средств|руб|₽).{0,40}(?:снял|сняли|снят|снима)'
                     r'|(?:снял\w*|сняли|снят\w*|снима\w*).{0,40}(?:деньг|денег|средств|руб|₽|карт)', text)
    )


_TRIED = re.compile(
    r'уже\s+(?:вс[её]\s+)?(?:пробовал\w*|попробовал\w*|перепробовал\w*|делал\w*|сделал\w*)|перепробовал\w*'
    r'|пробовал\w*\s+(?:через\s+|в\s+|на\s+)?(?:разн\w*|все|вс[её]|други\w*|несколько)'
    r'|не\s+помог\w*|не\s+помогает|ничего\s+не\s+(?:помог\w*|измен\w*|поменял\w*|меня\w*)|(?:' + STILL_FAILING + r')\s+не\b'
    r'|вс[её]\s+(?:уже\s+)?(?:пере|по)?пробовал\w*'
)
_LONG_OUTAGE = re.compile(
    r'(?<!на\s)(?<!в\s)(?:уже\s+|больше\s+|более\s+|около\s+|почти\s+|целую\s+|всю\s+)?недел[юиья]\b'
    # «На 60 дней» must not match from its second digit («0 дней»).
    r'|(?<![\w])(?<!на\s)(?:\d+|два|три|четыре|пять|несколько|пару|пара)(?:-?(?:х|й|ий|ой|ый|ти|е))?\s+(?:дн(?:я|ей)|день|сут(?:ки|ок))\b(?!\s+назад)'
    r'|(?:второй|третий|четв[её]ртый|пятый)\s+день|(?:целый|весь)\s+день|(?:уже|больше|более|почти|целый)\s+месяц\w*'
    r'|давно\s+(?:уже\s+)?не\s+(?:работа|подключ|грузит|открыва)'
)
# «Впн оплачен ещё на 60 дней вперёд», «осталось 20 дней», «подписка 30 дней», «купил 3 дня назад»: the subscription
# term, not the outage. «Подписка уже 3 дня не работает» is the outage: «уже» stands between.
_TERM_BEFORE = re.compile(
    r'(?:(?:о|про)плач\w*|оплат\w*|осталос\w*|остал(?:ось|ась|ись)|оста[её]тся|продлил\w*|продлен\w*|продлён\w*|куплен\w*'
    r'|купил\w*|подписк\w*|тариф\w*|срок\w*|ещ[её]|на|в)\s+(?:ещ[её]\s+)?$'
)
_TERM_AFTER = re.compile(r'^\s*(?:вперед|вперёд|подписк|оплач|оплат|остал|назад|до\s+конц|по\s+подписк)')


def long_outage(text: str) -> bool:
    """«Второй день не работает», «уже неделю»: the failure lasts days. A paid term («оплачен на 60 дней») is not that."""
    text = (text or '').casefold()
    for match in _LONG_OUTAGE.finditer(text):
        before, after = text[max(0, match.start() - 30):match.start()], text[match.end():match.end() + 25]
        if not (_TERM_BEFORE.search(before) or _TERM_AFTER.search(after)):
            return True
    return False


_PROMISE = re.compile(
    r'попробую|попробуем|сейчас\s+(?:сделаю|поменяю|проверю|попробую|гляну)|(?<![а-яё])щас(?![а-яё])|посмотрю|отпишусь|напишу',
    re.IGNORECASE,
)
_TECH_FAILURE = re.compile(
    r'не\s+работа\w*|не\s+подключ\w*|не\s+грузит|не\s+загружа\w*|не\s+открыва\w*|не\s+заработал\w*|недоступн\w*'
    r'|(?:плохо|ужасно)\s+работа\w*|нет\s+интернет\w*|\bn[\\/]a\b|н/д'
)
_BASIC_STEPS = (
    r'(?:смен|друг|выбер|выбра|переключ)\w*[^.\n]{0,30}(?:сервер|локаци)|сервер\w*[^.\n]{0,20}(?:смен|друг)|' + _AUTO,
    r'обнов\w*[^.\n]{0,30}(?:подписк|список|сервер)',
    r'перезапуст|перезагруз',
    r'wi.?fi|мобильн\w*\s+(?:сет|интернет)|сотов',
)


def basic_steps_given(answer: str) -> bool:
    """The usual «смените сервер / обновите подписку / перезапустите» template."""
    text = (answer or '').casefold()
    return sum(bool(re.search(pattern, text)) for pattern in _BASIC_STEPS) >= 2


def diagnostics_exhausted(question: str, history: list) -> bool:
    """«Уже пробовал», «неделю не работает, всё пробовал» or a new «не работает» after the template: a new round of the
    same steps won't help.

    Since 03.12.2026 a failure that lasts days («второй день плохо работает») gets one round of steps first: the team
    takes it after our steps did not help or when the customer says everything was already tried.
    """
    text = question.casefold()
    # Payments have their own checks; a client missing from the App Store gets the region instructions.
    if re.search(r'плат[её]ж|оплат|попол|деньг|списал|чек\b|app\s*store|апп?\s*стор|аппстор|эпп\s*стор|google\s*play|плей\s*маркет', text):
        return False
    tried = bool(_TRIED.search(text) or re.search(r'та\s+же\s+(?:ошибк|тема|проблем)|то\s+же\s+самое|вс[её]\s+так\s+же', text))
    steps_given = any(item.role == 'assistant' and basic_steps_given(getattr(item, 'content', '') or '') for item in history[-6:])
    if long_outage(text) and (tried or (steps_given and _TECH_FAILURE.search(text))):
        return True
    # «Попробую щас, если не ок — напишу»: a promise to try is not a failed attempt.
    if _PROMISE.search(text) and not tried:
        return False
    if tried:
        # «Пробовал переподключаться» before any of our steps: give them first; «сменил сервер, обновил» counts as done.
        return steps_given or basic_steps_given(text)
    # A bare «не работает» right after our steps; a longer message describes the problem and gets an answer.
    return steps_given and bool(_TECH_FAILURE.search(text)) and len(text) <= 40


def guarantee_question(question: str) -> bool:
    text = (question or '').casefold()
    hypothetical = re.search(r'гаранти|если\s+(?:вдруг\s+|у\s+меня\s+)?(?:\w+\s+)?не\s+(?:заработа|подойд|понрав|будет\s+работ)', text)
    claim = re.search(r'верните|вернуть\s+(?:мне\s+)?деньги\s+за|оформ\w*\s+возврат|хочу\s+(?:вернуть|возврат)|оплатил|купил|списал', text)
    return bool(hypothetical) and not claim


def mandatory_handoff(question: str, history: list) -> str | None:
    if guarantee_question(question):
        return None
    text = question.casefold()
    recent_user = ' '.join(getattr(item, 'content', '') or '' for item in history[-6:] if item.role == 'user')
    payment_context = text + ' ' + recent_user.casefold()
    charge_pattern = _CHARGE
    denial_pattern = (
        r'не\s+(?:подписывал\w*|подключал\w*|оформлял\w*|заказывал\w*|покупал\w*|давал\w* согласия)|без\s+(?:моего\s+)?согласия'
        r'|незнаком\w* списан|не\s+мо[яё]\s+подписк|(?:подписк\w*|услуг\w*)\s+(?:у\s+меня\s+)?(?:никогда\s+)?не\s+было'
    )
    if (
        re.search(charge_pattern, payment_context)
        and re.search(denial_pattern, payment_context)
        and (re.search(charge_pattern, text) or re.search(denial_pattern, text) or manual_review_followup(question))
    ):
        return 'unrecognized_charge'
    if unwanted_renewal(question):
        return 'unwanted_renewal'
    if reason := money_handoff(question):
        return reason
    # «Отключите автопродление», «хочу отменить подписку» without a charge or a refund: the customer turns it off
    # in the bot or the cabinet (self_service_cancellation answers). A disputed charge still goes to the team.
    if cancellation_request(question) and not self_service_cancellation(question):
        return 'subscription_cancellation'
    if manual_review_followup(question) and cancellation_request(recent_user) and not self_service_cancellation(recent_user):
        return 'subscription_cancellation'
    if subscription_restricted(question):
        return 'subscription_restricted'
    if re.fullmatch(r'\s*(?:человек|оператор|админ)[!.?\s]*', text):
        return 'human'
    human = re.search(r'(?:позов\w*|зови|свяж\w*|соедин\w*|подключ\w*|хочу поговорить|нужен|нужна)\s+(?:меня\s+)?(?:с\s+)?(?:жив\w*\s+)?(?:человек\w*|оператор\w*|админ\w*|поддержк\w*)', text)
    if human and not re.search(r'не\s*$', text[:human.start()]):
        return 'human'
    if re.search(r'(?:можно|может|хочу|пусть).{0,35}(?:ответит|ответить|поговорить).{0,20}(?:не\s+бот|человек|сотрудник)|(?:можно|хочу)\s+не\s+бота?\b', text):
        return 'human'
    # «Лучше передайте обращение на проверку», «переведите на оператора».
    if re.search(r'передайте\s+(?:это\s+)?обращение|передайте\s+.*команде'
                 r'|передайте\s+(?:\w+\s+){0,2}?(?:на\s+проверку|специалист\w*|оператор\w*|человеку|сотрудник\w*|в\s+поддержку|дальше)'
                 r'|(?:переведите|переключите)\s+(?:меня\s+)?на\s+(?:жив\w*\s+)?(?:человек|оператор|специалист|сотрудник|поддержк)', text):
        return 'human'
    if _REFUND.search(text) or re.fullmatch(r'\s*воз[а-яё]{0,3}в?рат[а-яё]*[.!?\s]*', text):
        return 'refund'
    if account_transfer_request(question):
        return 'account_transfer'
    if partnership_offer(question):
        return 'partnership'
    if compensation_code_request(question):
        return 'compensation_code'
    if price_mismatch(question):
        return 'price_mismatch'
    if re.search(r'списал\w*.*(?:продлен|продлён|продление)', text) and re.search(r'(?:срок|подписк).*не (?:измен|продл)', text):
        return 'payment_dispute'
    previous = ' '.join(getattr(item, 'content', '') or '' for item in history[-4:]).casefold()
    technical = bool(re.search(r'vpn|впн|сервер|приложени|incy|happ|подключени', text + ' ' + previous))
    failed = bool(re.search(r'не помог\w*|(?:' + STILL_FAILING + r')\s+не работает|не заработал', text))
    actions = sum(bool(re.search(pattern, text)) for pattern in (
        r'перезапуст|перезагруз', r'сервер|локаци|' + _AUTO, r'wi.?fi|мобильн', r'обновил', r'заново|повторн\w* импорт',
    ))
    if technical and failed and (actions >= 2 or re.search(r'вс[её]\s+(?:это\s+)?(?:уже\s+)?(?:пробовал|сделал)', text)):
        return 'diagnostics_failed'
    if diagnostics_exhausted(question, history):
        return 'diagnostics_failed'
    return None


def cancellation_blocked(text: str) -> bool:
    """«Не отменяется подписка», «не могу отменить, а деньги списывают»; a stuck autopay toggle alone stays self-service."""
    text = text.casefold()
    if not re.search(r'не\s+отмен\w*ся|не\s+отключа\w*ся|не\s+(?:получается|получилось|удаётся|удается|удалось|могу|смог\w*|выходит)\s+(?:[\w-]+\s+)?(?:отменить|отключить|отписаться|отказаться)', text):
        return False
    subscription = re.search(r'подписк|услуг', text) and not re.search(r'автопл|автопрод|авто\s*списан', text)
    return bool(subscription or re.search(_CHARGE + r'|деньг', text))


def cancellation_request(question: str) -> bool:
    text = question.casefold()
    if cancellation_blocked(text):
        return True
    if re.search(r'\bне\s+(?:хочу\s+)?(?:отмен|отключ|отпис)', text) or re.match(r'^\s*как\b', text):
        return False
    action = re.search(r'\b(?:отмените|отключите|уберите|отпишите|прекратите)\b|(?:хочу|прошу|можете|пожалуйста)\s+(?:мне\s+)?(?:отменить|отключить|отписать|прекратить)', text)
    # «Есть ли возможность отменить подписку?» and «Отмена вашей услуги» ask for a cancellation, not for the autopay toggle.
    possible = re.search(r'(?:можно|возможно|есть\s+(?:ли\s+)?возможность|могу|получится)\s+(?:ли\s+)?(?:как[\s-]?(?:то|нибудь)\s+)?(?:мне\s+)?'
                         r'(?:отменить|отказаться\s+от)\s+(?:[\w-]+\s+)?(?:подписк|услуг|тариф)', text)
    noun = re.match(r'^\W*отмен[аеуы]\s+(?:[\w-]+\s+)?(?:подписк|услуг)', text)
    unused = re.search(_CHARGE, text) and re.search(r'не\s+пользу(?:юсь|емся)', text)
    return bool((action and re.search(r'подписк|авто\w*плат|авто\w*продл|списан|списыва|снимают|отпишите\s+меня', text)) or possible or noun or unused)


def manual_review_followup(question: str) -> bool:
    return bool(re.fullmatch(r'[?\s]+|\s*(?:уже\s+)?(?:отменили|отключили|отписали|ну что|не пользуюсь|я (?:им )?не пользуюсь|я не подписывался)[?!.\s]*', question, re.IGNORECASE))


AUTOPAY_OFF_ANSWER = (
    'Автопродление можно выключить самостоятельно:\n'
    '• в боте https://t.me/SligVPN_bot — Мои подписки → выберите подписку → Автоплатеж → Выключить;\n'
    '• на сайте https://web.slig.app/subscriptions — переключатель «Автопродление» на карточке подписки.\n'
    'Подписка продолжит работать до конца оплаченного срока.'
)
CANCEL_REFUND_NOTE = 'Если нужен возврат денег — напишите, передам команде.'
# «Хочу отписаться» without «подписку»; not from a mailing, a channel or notifications.
_UNSUBSCRIBE = re.compile(
    r'отпис(?:аться|ать\s+меня|ывайте|ать|ываюсь)\b(?!\s+(?:\w+\s+)?от\s+(?:рассылк|уведомлен|канал|сообщени|спам|новост|бот))'
)
_AUTOPAY_OFF = re.compile(
    r'(?:отключите|выключите|уберите|отмените|отключить|выключить|убрать|отменить)\s+(?:мне\s+)?(?:[\w-]+\s+)?'
    r'(?:авто\s*-?\s*(?:продл|плат|списан)|автопродл|автопл|автосп)\w*'
)
# A charge that already happened, a refund or a dispute: the team checks it, the answer is not self-service.
_MONEY_COMPLAINT = re.compile(
    r'(?<!бы\s)(?<!не\s)\b(?:спис|снима|снял|сняли|снят)\w*|деньг\w*\s+(?:\w+\s+)?(?:ушл|пришл|сняли|списали)'
    r'|возврат|' + _RETURN + r'|верните|\d\s*(?:₽|р\b|руб)|чарджб|спорн|незнаком'
    r'|не\s+(?:подписывал|оформлял|заказывал|подключал|просил|хотел)\w*|без\s+(?:моего\s+)?(?:спроса|согласия|предупреждени)'
    r'|не\s+пользу(?:юсь|емся)'
)


def self_service_cancellation(question: str) -> str | None:
    """«Отключите автопродление», «хочу отменить подписку», «отписаться» without a charge: how to turn the renewal off.

    The subscription works till the end of the paid term; for a cancelled subscription the refund is offered as a
    handoff on request. None for a disputed or unwanted charge, a refund or a cancellation that does not go through.
    """
    text = (question or '').casefold()
    # «Как отключить автопродление?» is a how-to question: the navigation answers it.
    how_to = re.match(r'^\W*(?:а\s+)?как\b', text)
    if not (cancellation_request(question) or (not how_to and (_UNSUBSCRIBE.search(text) or _AUTOPAY_OFF.search(text)))):
        return None
    # «Не могу отключить автопродление»: the steps did not work for the customer, the model looks into it.
    if cancellation_blocked(text) or _MONEY_COMPLAINT.search(text) or re.search(
            r'\bне\s+(?:хочу\s+|(?:могу|получается|получилось|удаётся|удается|удалось|выходит|смог\w*)\s+(?:[\w-]+\s+)?)?'
            r'(?:отмен|отключ|отпис|выключ)', text):
        return None
    # «Отключите автопродление», «отменить продление подписки» turn off the renewal; «отменить подписку» may want money back.
    autopay_only = re.search(r'авто\s*-?\s*(?:продл|плат|списан)|автопродл|автопл|автосп|продлени|списани', text) and not re.search(
        r'подписк\w*\s+(?:и|а\s+также)\s+(?:авто|продлени)|отпис', text)
    return AUTOPAY_OFF_ANSWER if autopay_only else AUTOPAY_OFF_ANSWER + '\n' + CANCEL_REFUND_NOTE


# «Дали промокод на 3 дня из-за перебоев, но сообщение пропало»: a compensation code, not a prize from the wheel.
COMPENSATION_ANSWER = 'Передаю команде — пришлём код компенсации ещё раз, подождите, пожалуйста.'
_COMPENSATION = re.compile(
    r'перебо\w*|(?<![\w])сбо(?:й|я|е|ю|ем|ев|ями|ях)(?![\w])|компенсац\w*|извинени\w*|\bday\w*'
    r'|(?:на|в)\s+\d+\s+(?:дн|день|дня|сут)'
)
_CODE_WORD = re.compile(r'промо\w*|промик\w*|(?<![\w])код\w*')
_CODE_LOST = re.compile(
    r'не\s+успел\w*|потер\w*|пропал\w*|исчез\w*|удал\w*|забыл\w*|не\s+помн\w*'
    r'|не\s+(?:могу|можем|получается|получилось|удаётся|удается|удалось)\s+(?:\w+\s+)?(?:найти|посмотреть|вспомнить|увидеть|открыть|скопировать)'
    r'|как(?:ой|ая)\s+(?:\w+\s+)?(?:был|была|код)|где\s+(?:\w+\s+)?(?:код|промо)|пришлите|скиньте|отправьте|напомните|верн\w*'
    r'|восстанов\w*|повтор\w*|ещ[её]\s+раз'
)


def compensation_code_request(question: str) -> bool:
    """A lost promo code that was given for an outage: the team sends it again (the wheel answer would be wrong)."""
    text = (question or '').casefold()
    return bool(_CODE_WORD.search(text) and _COMPENSATION.search(text) and _CODE_LOST.search(text)
                and not re.search(r'колес|выигр|вращен|wheel', text))


HAPP_RECOVERY = (
    'Для Happ попробуйте ещё так:\n'
    '• Сохраните свою ссылку подписки.\n'
    '• В самом конце настроек: Сброс → Сброс пользовательских настроек.\n'
    '• После сброса: Настройки → Пинг → выберите TCP.\n'
    '• Затем обновите подписку в приложении и перезапустите устройство.\n\n'
    'Если после этих шагов не заработает, напишите — передам обращение команде.'
)


def happ_recovery_step(question: str, history: list, state: dict) -> tuple[str | None, str | None]:
    progress = dict(state.get('diagnostics') or {})
    failed = bool(re.search(r'не помог\w*|не работает|не заработал|та же ошибк|не уда[её]тся|' + STILL_FAILING, question, re.IGNORECASE))
    previous = next((item.content or '' for item in reversed(history) if item.role == 'assistant'), '')
    context = question + ' ' + previous + ' ' + ' '.join(item.content or '' for item in history if item.role == 'user')
    if not progress.get('awaiting_app') and not re.search(r'\b(?:vpn|впн|happ|incy|хапп|хэпп)\b|сервер', context, re.IGNORECASE):
        return None, None
    basic_advice = bool(re.search(r'обнов\w*|перезапуст\w*|перезагруз\w*|друг\w* сервер|смен\w* сервер|' + _AUTO, previous, re.IGNORECASE))
    if not failed and not progress.get('awaiting_app'):
        return None, None
    client = None
    for item in [question] + [item.content or '' for item in reversed(history) if item.role == 'user'] + [previous]:
        pattern = r'\b(?:happ|incy|хапп|хэпп|инси|v2rayng|streisand|shadowrocket)\b'
        stripped = re.sub(r'\bне\s+(?:в\s+)?' + pattern, '', item, flags=re.IGNORECASE)
        names = re.findall(pattern, stripped, re.IGNORECASE)
        if names:
            if len({name.casefold() for name in names}) == 1:
                client = 'happ' if names[0].casefold() in {'happ', 'хапп', 'хэпп'} else 'other'
            break
        if re.search(pattern, item, re.IGNORECASE):
            break
    attempted = progress.get('happ_recovery_offered') or bool(re.search(r'пинг.*tcp|tcp.*пинг|сброс.*(?:пользовательск|настро)', previous + '\n' + question, re.IGNORECASE | re.DOTALL))
    if attempted and failed:
        return None, 'diagnostics_failed'
    if not (basic_advice or progress.get('awaiting_app') or re.search(r'вс[её].*(?:пробовал|сделал)', question, re.IGNORECASE)):
        return None, None
    if client == 'happ':
        progress.update(happ_recovery_offered=True, awaiting_app=False)
        state['diagnostics'] = progress
        return HAPP_RECOVERY, None
    if client is None and not progress.get('awaiting_app'):
        progress['awaiting_app'] = True
        state['diagnostics'] = progress
        return 'Какое VPN-приложение вы используете? Это нужно, чтобы предложить следующий шаг именно для него.', None
    if client is None and progress.get('awaiting_app') and (failed or re.search(r'не знаю|не помню', question, re.IGNORECASE)):
        return None, 'diagnostics_failed'
    return None, None


def subscription_restricted(text: str) -> bool:
    return bool(re.search(r'подписк\w*\s+(?:(?:временно|сейчас)\s+)?(?:ограничена|заблокирована)\b', text, re.IGNORECASE))


def repeated_diagnostics(answer: str, question: str, history: list, has_image: bool = False) -> bool:
    if re.search(r'\bповтори(?:те)?\b|ещ[её] раз.*(?:инструкц|шаг)', question, re.IGNORECASE):
        return False
    if not has_image and not re.search(r'не работает|не помог\w*|не заработал|та же ошибк|' + STILL_FAILING, question, re.IGNORECASE):
        return False
    previous = next((item.content or '' for item in reversed(history) if item.role == 'assistant'), '')
    if not previous or not re.search(r'vpn|впн|сервер|incy|happ|приложени|подключ', previous + ' ' + question, re.IGNORECASE):
        return False

    def normalized(text):
        return ' '.join(re.findall(r'[а-яёa-z0-9]+', unescape(re.sub(r'<[^>]*>', '', text)).casefold()))

    current, prior = normalized(answer), normalized(previous)
    if len(current) >= 60 and SequenceMatcher(None, current, prior).ratio() >= 0.82:
        return True
    actions = (
        r'перезапуст|перезагруз', r'обнов\w*.*(?:сервер|подписк)|(?:сервер|подписк).*обнов',
        r'(?:друг\w*|смен\w*|выбер\w*).*(?:сервер|локаци)|' + _AUTO, r'wi.?fi|мобильн\w* сет|сотов\w*',
        r'импорт|заново добав|повторно добав', r'переустанов',
        r'пинг.*tcp|tcp.*пинг', r'сброс.*настро',
    )
    current_actions = {i for i, pattern in enumerate(actions) if re.search(pattern, current)}
    prior_actions = {i for i, pattern in enumerate(actions) if re.search(pattern, prior)}
    return len(current_actions) >= 2 and current_actions <= prior_actions


def repeated_clarification(answer: str, question: str, history: list) -> bool:
    if re.search(r'повтор|ещ[её] раз|продублир', question, re.IGNORECASE):
        return False
    if not re.search(r'\?|(?:^|[.!]\s+|\n)\s*(?:пришлите|уточните|сообщите|напишите)', answer, re.IGNORECASE):
        return False
    def normalized(text):
        return ' '.join(re.findall(r'[а-яёa-z0-9]+', unescape(re.sub(r'<[^>]*>', '', text)).casefold()))
    current = normalized(answer)
    previous = [normalized(item.content or '') for item in history if item.role == 'assistant'][-2:]
    return len(current) >= 60 and len(previous) == 2 and all(SequenceMatcher(None, current, old).ratio() >= 0.9 for old in previous)


def repeated_answer(answer: str, question: str, history: list) -> bool:
    """One earlier identical reply in the dialogue is enough: the user did not move the case forward."""
    if re.search(r'повтор|ещ[её] раз|продублир', question, re.IGNORECASE):
        return False

    def normalized(text):
        words = re.findall(r'[а-яёa-z0-9]+', unescape(re.sub(r'<[^>]*>', '', text)).casefold())
        return ' '.join(words[1:] if words[:1] == ['здравствуйте'] else words)

    current = normalized(answer)
    return bool(current) and any(normalized(item.content or '') == current for item in history if item.role == 'assistant')


# «Откройте https://web.slig.app в обычном браузере» ten times in a row, three identical «не могу оплатить» answers.
REPEAT_SHARE = 0.7
REPEAT_MIN_WORDS = 10


def _reply_words(text: str) -> set[str]:
    return set(re.findall(r'[а-яёa-z0-9]+', unescape(re.sub(r'<[^>]*>', '', text or '')).casefold())) - {'здравствуйте'}


def repeated_reply(answer: str, question: str, history: list) -> bool:
    """The new reply nearly repeats one of the agent's two previous replies: more than REPEAT_SHARE of the words are
    shared. The dialogue goes in circles, so the team takes it instead of a third copy."""
    if re.search(r'повтор|ещ[её] раз|продублир|напомн', question or '', re.IGNORECASE):
        return False
    current = _reply_words(answer)
    if len(current) < REPEAT_MIN_WORDS:
        return False
    previous = [getattr(item, 'content', '') or '' for item in history if getattr(item, 'role', '') == 'assistant'][-2:]
    for old in previous:
        words = _reply_words(old)
        if words and len(current & words) / max(len(current), len(words)) > REPEAT_SHARE:
            return True
    return False


def auto_select_advised(history: list, last: int = 1) -> bool:
    """One of the last ``last`` replies of the agent already advised «Авто выбор»."""
    replies = [getattr(item, 'content', '') or '' for item in history if getattr(item, 'role', '') == 'assistant'][-last:]
    return any(re.search(_AUTO, reply, re.IGNORECASE) for reply in replies)


_CONNECTIVE = re.compile(r'^\W*(?:затем|потом|после|если|также|тоже|и|а|ещ[её]|или|это|он|она|там|так)\b', re.IGNORECASE)


def drop_repeated_auto_select(answer: str, question: str, history: list) -> str:
    """The previous reply already advised «Авто выбор»: the new one does not open with the same advice again.

    Only a leading sentence is dropped, and only when a self-contained rest of the answer remains; a customer who asks
    about «Авто выбор» itself keeps the whole answer.
    """
    if not answer or not auto_select_advised(history) or re.search(_AUTO, question or '', re.IGNORECASE):
        return answer
    greeting = re.match(r'\s*(?:здравствуйте|добр(?:ый|ое)\s+\w+|привет)[!.,]?\s*', answer, re.IGNORECASE)
    start = greeting.end() if greeting else 0
    sentence = re.match(r'(?:[^.!?\n]|[.!?](?=\S))+[.!?]*[ \t]*\n?', answer[start:])
    if not sentence or not re.search(_AUTO, sentence.group(0), re.IGNORECASE):
        return answer
    rest = answer[start + sentence.end():]
    visible = re.sub(r'<[^>]*>', '', rest).strip()
    if len(visible) < 40 or _CONNECTIVE.match(visible):
        return answer
    return answer[:start] + rest.lstrip()


def handoff_answer(reason: str, question: str, history: list = ()) -> str:
    if reason == 'partnership':
        return 'Спасибо за предложение о сотрудничестве! Передаю его команде, пожалуйста, подождите.'
    if reason == 'subscription_cancellation':
        return 'Передаю запрос на отмену подписки команде для ручной проверки. Отмена пока не подтверждена.'
    if reason == 'unrecognized_charge':
        return 'Передаю обращение о незнакомых списаниях команде для ручной проверки и запроса на отключение. Отмена и возврат пока не подтверждены.'
    if reason == 'compensation_code':
        return COMPENSATION_ANSWER
    if not re.search(r'[а-яё]', question, re.IGNORECASE):
        return 'I am passing your request to the support team for review. Please wait.'
    if (reason == 'diagnostics_failed' and long_outage(question) and not _TRIED.search(question.casefold())
            and not auto_select_advised(history, last=3)):
        # Days without VPN: the team takes it, and one quick step may solve it before they answer — unless
        # «Авто выбор» was just advised: a copy of it would only repeat our previous answer.
        return NOTICE + '\n\n' + OUTAGE_STEP
    if reason == 'unwanted_renewal':
        # The devices question from the same message is self-service: it should not wait for the team.
        devices = '\n\n' + DEVICES_EXCEEDED_HELP if devices_exceeded(question) else ''
        return 'Передаю обращение о списании за автопродление команде для проверки. Возврат пока не подтверждён.\n\n' + AUTOPAY_OFF_HELP + devices
    return NOTICE


_STORE = r'app\s*store|апп?\s*стор|аппстор|эпп\s*стор'
_APP_NAME = r'happ|incy|хапп|хэпп|инси'
_PLATFORMS = {
    'Android': r'android(?!\s*tv)|андроид(?!\s*тв)', 'iPhone/iPad': r'iphone|ipad|ios|айфон', 'Windows': r'windows|виндов',
    'macOS': r'macos|макбук|mac\b', 'Android TV': r'android\s*tv|андроид\s*тв|google\s*tv|гугл\s*тв',
}
# The approved instructions contain this phrase: its copy in the history means they were already sent.
_REGION_HELP_MARK = 'сменить регион Apple Account'
# Clients the panel answers with «Приложение не поддерживается»; V2RayNG, v2rayN and V2Box are left to the model.
_UNSUPPORTED_CLIENTS = (
    ('Shadowrocket', re.compile(r'shadow\s*rocket|ш[аэ]д[оа]у?\s*рокет', re.IGNORECASE)),
    ('Streisand', re.compile(r'streisand|стр[еэ]йз[аэ]нд', re.IGNORECASE)),
)
_SHADOWROCKET = _UNSUPPORTED_CLIENTS[0][1]
# Every unsupported-client answer has this phrase: it is given once per dialogue.
_UNSUPPORTED_MARK = 'с нашей подпиской не работает. Для подключения используйте Happ или Incy'


def unsupported_client_answer(name: str) -> str:
    return (f'{name} {_UNSUPPORTED_MARK} и добавьте в приложение ссылку своей подписки. '
            'Если на iPhone они не находятся в App Store, напишите — подскажу, как их установить.')


SHADOWROCKET_ANSWER = unsupported_client_answer('Shadowrocket')


def region_help_given(history: list) -> bool:
    return any(item.role == 'assistant' and _REGION_HELP_MARK in (getattr(item, 'content', '') or '') for item in history)


def region_change_refused(question: str, history: list) -> bool:
    """«Не хочу менять регион», «деньги на балансе Apple ID», «семейный доступ»: the region change is not an option."""
    text = question.casefold()
    change = re.search(
        r'не\s+(?:хочу|могу|получается|получилось|выходит|вышло|удаётся|удается|удалось|буду|стану)\s+(?:[\w-]+\s+){0,2}?(?:меня(?:ть|ю|ем)|смен|поменя|измен)\w*'
        r'|регион\w*\s+(?:[\w-]+\s+)?не\s+(?:меня|смен|поменя|измен)\w*', text)
    obstacle = re.search(r'(?:деньг|денег|средств|остат|баланс)\w*\s+(?:[\w-]+\s+){0,2}?(?:apple|эпл)|семейн\w*\s+доступ|подписк\w*\s+(?:в\s+)?(?:apple|эпл)', text)
    region = re.search(r'регион|apple|эпл|' + _STORE, text) or region_help_given(history)
    return bool((change or obstacle) and region)


def store_alternatives_answer(question: str = '') -> str:
    """Instead of a second copy of the region instructions: a separate Apple ID for the App Store, iPhone by default.

    Only Happ and Incy work with the subscription, so there is no other client to offer.
    """
    platform = next((name for name, pattern in _PLATFORMS.items() if re.search(pattern, question.casefold())), 'iPhone/iPad')
    if platform == 'iPhone/iPad':
        return APPLE_ID_ALTERNATIVE
    if platform in {'Android', 'Android TV'}:
        return ('Без магазина приложений Happ можно установить файлом APK: '
                'https://github.com/Happ-proxy/happ-android/releases/latest/download/Happ.apk. '
                'Затем добавьте в него ссылку своей подписки.')
    return (f'{platform}: Happ и Incy устанавливаются без магазина приложений — ссылки на установку есть в инструкции '
            'вашей подписки («Подключить устройство»).')


def apps_answer(question: str, history: list) -> str | None:
    text = question.casefold()
    previous = ' '.join(getattr(item, 'content', '') or '' for item in history[-4:]).casefold()
    client_told = any(item.role == 'assistant' and _UNSUPPORTED_MARK in (getattr(item, 'content', '') or '') for item in history)
    complaint = re.search(r'не\s|ошибк|поддерж|можно|подойд|подход|работа|подключ|\?', text)
    unsupported = next((name for name, pattern in _UNSUPPORTED_CLIENTS if pattern.search(text)), None)
    if unsupported and complaint and not client_told:
        return unsupported_client_answer(unsupported)
    store_context = bool(re.search(_STORE + r'|iphone|ipad|ios|айфон|айпад', text + ' ' + previous))
    app_word = r'\b(?:' + _APP_NAME + r')\b|приложени\w*|(?:' + _STORE + r')\w*'
    # «Нет» counts only next to the app or the store: «телеграм не работает, потому что нет впн» is not about the store.
    absent = bool(re.search(r'нету?\s+(?:ни\s+)?(?:[\w-]+\s+)?(?:в\s+)?(?:' + app_word + r')|(?:' + app_word + r')\s+(?:[\w-]+\s+){0,2}?нету?\b', text)) and not re.search(
        r'не\s+(?:работа|подключ|открыва|грузит|загружа)', text)
    missing = (
        bool(re.search(r'\b(?:happ|incy)\b', text + ' ' + previous))
        and bool(re.search(app_word + r'|скач|установ', text))
        and (absent or bool(re.search(r'недоступ|не (?:найти|вижу|отображ|доступ|могу (?:скачать|установить|найти))|не (?:скачива|устанавлива|наход)|не получается (?:скачать|установить|найти)', text)))
        and store_context
    )
    refused = region_change_refused(question, history)
    app_request = bool(re.search(r'каки\w* приложени|како\w* (?:приложени|клиент)|что скачать|приложени\w* скачать', text))
    followup = bool(re.match(r'^а (?:для|на)\b', text)) and bool(re.search(r'каки\w* приложени|incy|shadowrocket|v2rayng', previous))
    if not (app_request or followup or missing or refused):
        return None
    # The region instructions go once: a refusal or a second «нет в App Store» gets the other clients.
    if refused or (missing and region_help_given(history)):
        return store_alternatives_answer(question)
    if missing:
        prefix = (
            'Для подключения этой VPN-подписки на iPhone нужен VPN-клиент. Веб-кабинет не заменяет приложение.\n\n'
            if re.search(r'без приложени|веб.?верси|web.?верси', text) else ''
        )
        return prefix + APP_STORE_REGION_HELP
    platforms = [platform for platform, pattern in _PLATFORMS.items() if re.search(pattern, text)]
    if not platforms:
        return 'Подойдут Incy и Happ — они есть для ' + ', '.join(list(CLIENTS)[:-1]) + f' и {list(CLIENTS)[-1]}.'
    return '\n'.join(f'{platform}: {", ".join(CLIENTS[platform])}.' for platform in platforms)


_BLANK_PAGE = re.compile(r'бел\w*\s+(?:экран|страниц|лист)|пуст\w*\s+(?:экран|страниц)')
_PAGE_FAILED = re.compile(
    r'не\s+(?:откр|загружа|грузит|отвеча|нажима|переход)\w*|ничего\s+не\s+(?:происход|открыва|грузит)\w*'
    r'|(?:кнопк|ссылк|страниц)\w*\s+(?:[\w-]+\s+)?не\s+работа\w*|не\s+работа\w*\s+(?:кнопк|ссылк|страниц)'
)
# «Не открывается сайт / телеграм / приложение» stays a VPN case even right after a button.
_VPN_TARGET = re.compile(r'vpn|впн|сервер|telegram|телеграм|\bтг\b|ютуб|youtube|инстаграм|instagram|сайт|интернет|прилож')
_CLIENT_APP = re.compile(r'\b(?:happ|incy|хапп|хэпп|инси|v2ray\w*|streisand|v2box)\b')


def blank_page_answer(question: str, history: list) -> str | None:
    """«Белый экран» or «не открывается» after a button or a cabinet link: the page did not load, not a VPN failure."""
    text = question.casefold()
    previous = next((getattr(item, 'content', '') or '' for item in reversed(history) if item.role == 'assistant'), '')
    after_link = bool(re.search(r'кнопк|web\.slig\.app', previous, re.IGNORECASE))
    blank = bool(_BLANK_PAGE.search(text)) and not _CLIENT_APP.search(text) and (after_link or not _VPN_TARGET.search(text))
    failed = after_link and len(text) <= 80 and bool(_PAGE_FAILED.search(text)) and not _VPN_TARGET.search(text) and not _CLIENT_APP.search(text)
    if not (blank or failed):
        return None
    renew = ' → Продлить' if re.search(r'продл', previous, re.IGNORECASE) or re.search(r'продл', text) else ''
    return (
        'Похоже, страница не загрузилась. Откройте https://web.slig.app в обычном браузере (Safari или Chrome) '
        'и войдите через Telegram или по email.\n\n'
        f'Или сделайте то же в боте https://t.me/SligVPN_bot: Мои подписки → выберите подписку{renew}.'
    )


_PROMO_WORD = re.compile(r'\b(?:промо(?:[ -]?код\w*)?|промик\w*|promo\s*code)\b')
_WHEEL_SOURCE = re.compile(r'\b(?:кол[её]с\w*|wheel|вращен\w*|выигр\w*|выпал\w*.*(?:код|приз))\b')


def _wheel_context(text: str, history: list) -> str:
    # A suggested source in the bot's clarification is not evidence of a win.
    users = [item.content or '' for item in history[-8:] if item.role == 'user']
    return ' '.join([*users, text]).casefold()


def first_issue_answer(question: str, history: list, state: dict, *, has_image: bool = False) -> str | None:
    if state.get('issue') == 'payment_missing' or state.get('receipt_reported') or is_payment_missing(question):
        return None
    if has_image and question.strip().casefold() in {'', '[изображение]', '[фото]', 'вот', 'вот скрин'}:
        previous = next((item.content for item in reversed(history[-3:]) if item.role == 'user'), '')
        if payment_trouble(previous):
            return 'Уточните, пожалуйста: было списание денег или оплата остановилась на ошибке? Если деньги списали, повторно не платите.'
    if has_image and payment_trouble(question):
        return PAYMENT_TROUBLE_ANSWER
    text = question.casefold()
    if (_vpn_diagnostics_needed(text) and not state.get('renewal_verification')
            and not any(item.role == 'assistant' and basic_steps_given(item.content) for item in history[-6:])):
        return ('Выберите в приложении «Авто выбор» — он сам подберёт сервер. Переподключитесь. Сравните работу через Wi-Fi и мобильную сеть. '
                'Если проблема останется, напишите, какое у вас устройство и приложение, '
                'на какой сети возникают сбои и что именно происходит при подключении.')
    if (_PROMO_WORD.search(text) and not _WHEEL_SOURCE.search(_wheel_context(text, history))
            and not compensation_code_request(question) and not price_mismatch(question)
            and not re.search(r'ввод|ввест|встав|активир|примен|использ|куда', text)):
        return 'Уточните, пожалуйста, откуда у вас промокод: из акции, рассылки, от поддержки или из колеса?'
    return None


def wheel_reward_request(question: str, history: list, state: dict) -> bool:
    text = question.casefold()
    context = _wheel_context(text, history)
    if not _WHEEL_SOURCE.search(context):
        return False
    reward = bool(re.search(r'промо|промик|\bкод\w*|приз', context))
    recovery = bool(re.search(r'не успел|потер|пропал|исчез|скопир|восстанов|скин|пришл|получ|забрать|где.*(?:посмотр|найти|код)|покаж|верн', text))
    return (reward and recovery) or (state.get('issue') == 'wheel_reward' and bool(re.search(r'нет|скрин|код|где|пришл|повтор|найти', text)))


def paid_access_request(question: str) -> bool:
    text = question.casefold()
    paid = bool(re.search(r'оплатил|оплач|заплатил|(?:оплат\w*|плат[её]ж).*(?:произвед|прош[её]л|прошла|соверш)|деньги.*спис', text))
    access = bool(re.search(r'включ|активир|доступ|не работ|не подключ|не продл|ист[её]к|не обнов|0\s*дн|нет.*подпис', text))
    installation = bool(re.search(r'установ|скач|app\s*store|апп.?стор', text))
    # «Ваш ещё месяц проплачен, а не работает» is a VPN failure: no payment check, no receipt.
    return (paid and access and not installation and not is_topup_without_renewal(question)
            and not paid_period_complaint(question))


_ON_TOPIC = re.compile(
    r'vpn|впн|подписк|сервер|стран[аеуы]?\b|страны|локаци|оплат|тариф|устройств|приложени|подключ|прокси|proxy|сайт|сервис'
    r'|не\s+откр|не\s+работа|не\s+грузит|ютуб|youtube|telegram|телеграм|\bтг\b|инстаграм|instagram'
    r'|япони|казахстан|сша|америк|герман|нидерланд|голланд|финлянд|турци|польш|франц|англи|британ|эстони|латви|швеци|итали|испани|канад|кита|коре[яи]|грузи|армени|серби|оаэ|дубай',
    re.IGNORECASE,
)
_SCOPE_DISCLAIMER = re.compile(
    r'[ \t]*Я\s+помогаю\s+(?:только\s+)?(?:с|по)\s+(?:вопросам\s+)?SligVPN\b[^.!?\n]*[.!?]*'
    r'(?:[ \t]*\n?[ \t]*(?:Напишите|Задайте)[^.!?\n]{0,60}вопрос[^.!?\n]{0,60}[.!?]*)?',
    re.IGNORECASE,
)
_GREETING_ONLY = re.compile(r'^\W*(?:здравствуйте|привет|добр(?:ый|ое|ой)\s+\w+)?\W*$', re.IGNORECASE)


def drop_scope_disclaimer(answer: str, question: str) -> str:
    """The model writes «Я помогаю только с SligVPN» to on-topic questions too («добавьте Японию»): drop it there."""
    if not _ON_TOPIC.search(question or '') or not _SCOPE_DISCLAIMER.search(answer or ''):
        return answer
    stripped = _SCOPE_DISCLAIMER.sub('', answer)
    stripped = re.sub(r'[ \t]+\n', '\n', stripped)
    stripped = re.sub(r'\n{3,}', '\n\n', stripped).strip()
    if _GREETING_ONLY.match(re.sub(r'<[^>]*>', '', stripped)):
        return answer
    # «Здравствуйте.» that lost the rest of its line keeps its own paragraph.
    return re.sub(r'^((?:здравствуйте|привет)[.!])[ \t]+(?=\S)', r'\1\n\n', stripped, flags=re.IGNORECASE)


# Sentence start: text or line start, or after .!? — with an optional list marker, <b>/<i> and a leading emoji.
_START = r'((?:^|(?<=\n)|(?<=[.!?…])[ \t]+)[ \t]*(?:[-•*][ \t]+|\d+[.)][ \t]+)?(?:<[bi]>)?(?:[^\w\s<>.,!?]{1,3}[ \t]*)?)'
_GENITIVE = {
    'доступ': 'доступа', 'подписку': 'подписки', 'подписки': 'подписок', 'аккаунт': 'аккаунта', 'оплату': 'оплаты',
    'платёж': 'платежа', 'платеж': 'платежа', 'данные': 'данных', 'баланс': 'баланса', 'статус': 'статуса',
    'ссылку': 'ссылки', 'операции': 'операций', 'устройства': 'устройств', 'срок': 'срока',
}
_POSSESSIVE = {'ваш': 'вашего', 'вашу': 'вашей', 'ваши': 'ваших', 'вашей': 'вашей'}
# «Передал(а) X» → «X передан(о/а/ы)»: the object's own gender, never the speaker's.
_HANDED = {
    'обращение': ('обращение', 'передано'), 'запрос': ('запрос', 'передан'), 'вопрос': ('вопрос', 'передан'),
    'заявку': ('заявка', 'передана'), 'информацию': ('информация', 'передана'), 'данные': ('данные', 'переданы'),
}
_INFINITIVE = {
    'помочь': 'помогу', 'подсказать': 'подскажу', 'проверить': 'проверю', 'передать': 'передам', 'ответить': 'отвечу',
    'уточнить': 'уточню', 'объяснить': 'объясню', 'показать': 'покажу', 'разобраться': 'разберусь',
}


def _cap(word: str, upper: bool) -> str:
    return word[:1].upper() + word[1:] if upper else word


def neutral_self_reference(text: str) -> str:
    """«Понял», «Рада помочь», «Проверила:» → forms without grammatical gender. Only safe, fixed phrases are rewritten."""
    if not text:
        return text

    def start(pattern, pronoun):
        # The pronoun «я» is part of the phrase; the replacement is capitalised at a sentence start.
        return re.compile(_START + (r'я[ \t]+' if pronoun else r'(?:я[ \t]+)?') + pattern, re.IGNORECASE)

    def after_pronoun(pattern):
        return re.compile(r'(?<=[,;:—–(])([ \t]+)я[ \t]+' + pattern, re.IGNORECASE)

    def apply(pattern, make, pronoun=False):
        nonlocal text
        text = start(pattern, pronoun).sub(lambda m: m.group(1) + make(m, True), text)
        text = after_pronoun(pattern).sub(lambda m: m.group(1) + make(m, False), text)

    stop = r'(?=[ \t]*(?:[.,!:;—–)]|$))'
    apply(r'понял(?:а)?(?:[ \t]+вас)?' + stop, lambda m, up: _cap('понятно', up))
    apply(r'рад(?:а)?,[ \t]+что\b', lambda m, up: _cap('хорошо, что', up))
    # «Отлично, рад, что заработало»: after a comma the pronoun is usually dropped.
    text = re.sub(r'(?<=[,;:—–])([ \t]+)(?:очень[ \t]+)?рад(?:а)?(?=,[ \t]+что\b)', r'\1хорошо', text, flags=re.IGNORECASE)
    apply(r'рад(?:а)?[ \t]+(?:это[ \t]+)?слышать', lambda m, up: _cap('отлично', up))
    apply(r'(?:проверил|посмотрел)(?:а)?' + r'(?=[ \t]*[:—–])', lambda m, up: _cap('проверка показала', up))
    apply(r'(?:проверил|посмотрел)(?:а)?[ \t]+(по[ \t]+(?:вашему[ \t]+)?(?:аккаунту|данным))(?=[ \t]*[:—–])',
          lambda m, up: _cap('проверка ', up) + m.group(2) + ' показала')

    def checked(m, up):
        owner, noun = (m.group(2) or '').casefold(), m.group(3).casefold()
        return _cap('проверка ', up) + (_POSSESSIVE[owner] + ' ' if owner else '') + _GENITIVE[noun] + ' показала'

    nouns = '|'.join(sorted(_GENITIVE, key=len, reverse=True))
    apply(r'проверил(?:а)?[ \t]+(?:(ваш|вашу|ваши|вашей)[ \t]+)?(' + nouns + r')(?=[ \t]*[:—–])', checked)
    apply(r'проверил(?:а)?' + r'(?=[ \t]*(?:[.,!]|$))', lambda m, up: _cap('проверено', up))
    def handed(m, up):
        owner, noun = (m.group(2) or '').casefold(), m.group(3).casefold()
        subject, participle = _HANDED[noun]
        owner = {'вашу': 'ваша'}.get(owner, owner)
        return _cap((owner + ' ' if owner else '') + subject + ' ' + participle, up)

    apply(r'передал(?:а)?[ \t]+(?:(ваш|ваше|вашу|ваши)[ \t]+)?(' + '|'.join(_HANDED) + r')\b', handed)
    apply(r'передал(?:а)?(?=[ \t]+команде\b|[ \t]*(?:[.,!]|$))', lambda m, up: _cap('передано', up))
    apply(r'не[ \t]+смог(?:ла)?(?=[ \t]+\w+(?:ть|ти|чь)(?:ся)?\b)', lambda m, up: _cap('не удалось', up))
    # «Должна быть ссылка» is about the link: only «я должен(а) …» is rewritten.
    apply(r'(?:должен|должна)(?=[ \t]+\w+(?:ть|ти|чь)(?:ся)?\b)', lambda m, up: _cap('нужно', up), pronoun=True)
    # «Рад(а) помочь!» → «Обращайтесь!»; «Буду рада помочь с настройкой» → «Помогу с настройкой».
    infinitives = '|'.join(_INFINITIVE)

    def offer(m):
        verb = m.group('verb').casefold()
        word = 'обращайтесь' if verb == 'помочь' and m.group('end') is not None else _INFINITIVE[verb]
        first = m.group('me') or m.group('extra') or m.group('adj')
        return _cap(word, first[:1].isupper()) + (m.group('end') or '')

    text = re.sub(
        r'(?:^|(?<=[\s,(>]))(?:(?P<me>я)[ \t]+)?(?P<extra>(?:буду|всегда)[ \t]+(?:(?:буду|всегда)[ \t]+)?)?(?P<adj>рад|рада|готов|готова)[ \t]+'
        r'(?:был[аи]?[ \t]+)?(?P<verb>' + infinitives + r')\b(?P<end>[ \t]*[.!,;)]|[ \t]*$)?',
        offer, text, flags=re.IGNORECASE | re.MULTILINE,
    )
    return text


def initial_greeting(answer: str, first_reply: bool) -> str:
    # A leading premium emoji is decoration: «🎧 Здравствуйте!» already greets.
    visible = re.sub(r'^[^\w]+', '', re.sub(r'<[^>]*>', '', answer))
    if first_reply and not re.match(r'здравств|привет|добр(?:ый|ое|ой)\b|hello\b|hi\b', visible, re.IGNORECASE):
        return 'Здравствуйте!\n\n' + answer
    return answer


def is_payment_missing(question: str) -> bool:
    return missing_topup(question) or bool(re.search(
        r'(?:деньги|плат[её]ж|пополнени\w*|оплата)\s+не\s+(?:приш|поступ|зачис|появ|отраз)|не\s+(?:приш|поступ|зачис|появ|отраз)\w*\s+(?:деньги|плат[её]ж|оплата)|баланс\s+не\s+попол|не\s+пополни\w*\s+баланс|(?:денег|средств)\s+на\s+балансе\s+нет',
        question, re.IGNORECASE,
    ))


def is_topup_without_renewal(question: str) -> bool:
    return bool(re.search(r'(?<!не )пополнил\w*\s+баланс', question, re.IGNORECASE)) and bool(
        re.search(r'подписк\w*\s+не\s+продл|не\s+продл\w*\s+подписк', question, re.IGNORECASE)
    ) and not re.search(r'списал|списан|авто|статус|когда|достат|не приш|не зачис', question, re.IGNORECASE)


def compact_knowledge(knowledge: list[dict], max_chars: int = 2400) -> list[dict]:
    result = []
    remaining = max_chars
    for item in knowledge:
        content = (item.get('content') or '')[:min(1200, remaining)]
        if not content or remaining < 100:
            break
        content = re.sub(r'(?:https?|vless|vmess|trojan|ss|happ|incy)://[^\s<>"\x27]+', '[ссылка из прошлого обращения скрыта]', content)
        content = re.sub(r'\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b', '[email из прошлого обращения скрыт]', content, flags=re.IGNORECASE)
        content = content[:remaining]
        result.append({**item, 'content': content})
        remaining -= len(content)
    return result


def deduplicate_answer(answer: str) -> str:
    answer = answer.strip()
    for _ in range(3):
        match = re.fullmatch(r'(.{80,}?)\s*\1', answer, re.DOTALL)
        if not match:
            break
        answer = match[1].strip()
    return answer


def unsupported_price(answer: str, question: str, catalog: str) -> bool:
    if not re.search(r'стоит|стоимост|цен[ауы]|поч[её]м\b', question, re.IGNORECASE):
        return False

    def amounts(text):
        values = re.findall(r'((?:\d{1,3}(?:[ \u00a0]\d{3})+|\d+)(?:[.,]\d{1,2})?)\s*(?:₽|руб\w*)', text, re.IGNORECASE)
        return {Decimal(''.join(value.split()).replace(',', '.')) for value in values}

    return bool(amounts(answer) - amounts(catalog))
