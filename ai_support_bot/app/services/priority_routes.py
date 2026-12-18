"""Priority rules run before navigation, recovery and model calls."""
import re
from dataclasses import dataclass


@dataclass(frozen=True)
class Route:
    reason: str | None = None
    answer: str | None = None


_PERSON = r'(?:человек|оператор|специалист|сотрудник|консультант|админ)\w*'
_HUMAN = re.compile(
    rf'\b(?:реальн|настоящ|жив)\w+\s+{_PERSON}\b'
    rf'|\b(?:дайте|дай|можно|хочу|позовите|соедините|переведите|свяжите|поговорить|общаться)'
    rf'(?:\s+(?:меня|мне|пожалуйста|с|на|к)){{0,3}}\s+{_PERSON}\b'
    r'|^(?:человека|оператора|специалиста)(?: пожалуйста)?$'
)


# Only match whole messages: a request for an operator may include a new issue.
_CONTACT = rf'(?:(?:живого|живым|живой|настоящего|реального) )?(?:{_PERSON}|поддержку)'
_WAIT_ONLY = re.compile(
    r'(?:(?:ну|а|ок|хорошо|пожалуйста|я|уже|все еще|еще раз|тогда) )*'
    r'(?:'
    r'(?:(?:дайте|дай|можно|хочу|нужен|позовите|соедините|подключите|переведите|свяжите|переключите|передайте) '
    r'(?:(?:меня|мне|пожалуйста|поговорить|обращение|с|на|к) ){0,4})?'
    rf'{_CONTACT}(?: (?:когда )?(?:ответит|подключится))?'
    r'|(?:жду|ждем|подожду|буду ждать|ожидаю|(?:сколько|как долго)(?: еще)? ждать)'
    rf'(?: ответа)?(?: от)?(?: {_CONTACT})?'
    rf'|когда(?: мне| уже)? (?:ответят|ответит|подключится|будет ответ)(?: {_CONTACT})?'
    rf'|где(?: мой| же)? {_CONTACT}'
    r')(?: по (?:этому же|тому же|этому) вопросу| по той же теме)?(?: пожалуйста)?'
)


def handoff_followup(question: str) -> bool:
    text = ' '.join(re.findall(r'\w+', question.casefold().replace('ё', 'е')))
    text = re.sub(r'\b(?:уже )?(?:\d{1,3} (?:минут[уы]?|час(?:а|ов)?)|час|полчаса)\b', '', text)
    return bool(_WAIT_ONLY.fullmatch(' '.join(text.split())))


_EMPTY = re.compile(
    r'\b(?:нов\w+|пуст\w+|друг\w+) (?:пуст\w+ )?(?:аккаунт|кабинет|профил|учетн)'
    r'|\b(?:аккаунт|кабинет|профил)\w* (?:нов\w+|пуст\w+|без подписки)'
)
_RETRY = re.compile(r'\b(?:снова|опять|все равно|по прежнему|так же|то же самое|не помог\w*|перезаш\w*)\b')


def priority_route(question: str, history: list) -> Route:
    text = ' '.join(re.findall(r'\w+', question.casefold().replace('ё', 'е')))
    if re.search(r'\bне хочу (?:больше )?(?:общаться|разговаривать|переписываться) с (?:ботом|роботом|ии)\b', text):
        return Route(reason='human')
    if re.search(r'\b(?:talk|speak|connect me) (?:to|with) (?:a )?(?:real person|human|live agent)\b', text) and not re.search(r'\b(?:not|don t)\b', text):
        return Route(reason='human')
    human = _HUMAN.search(text)
    if human and not re.search(r'\bне (?:надо |нужен |хочу |зовите |переводите )?$', text[:human.start()]):
        return Route(reason='human')
    previous = next((item.content or '' for item in reversed(history) if item.role == 'user'), '')
    empty = _EMPTY.search(text)
    if _EMPTY.search(previous.casefold().replace('ё', 'е')) and (empty or _RETRY.search(text)):
        return Route(reason='account_mismatch')
    if empty and _RETRY.search(text) and re.search(r'вход|войти|вош|заш|попада|открыва|созда', text):
        return Route(reason='account_mismatch')
    context = ' '.join(item.content or '' for item in history[-2:]).casefold()
    if (re.search(r'\b(?:happ|хапп?|хэпп?)\b', text + ' ' + context)
            and re.search(r'\b(?:нет|отсутствует|пропал\w*|не (?:вижу|найти|могу найти|наш\w+|нахожу))\b', text)
            and (re.search(r'\bустройств(?:а)?\b', text) or ('устройств' in context and re.search(r'раздел|вкладк|пункт|кнопк', text)))):
        return Route(answer='Откройте личный кабинет SligVPN или Telegram-бота сервиса. '
                            'Выберите свою подписку и откройте раздел «Устройства».')
    return Route()
