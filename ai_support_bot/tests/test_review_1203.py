"""Review of the live dialogues 27.11–03.12.2026: the phrases are the customers' own (anonymised)."""
import os
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

os.environ.setdefault('AISUP_MAIN_DATABASE_URL', '')
os.environ.setdefault('AISUP_INCLUDE_REMNAWAVE_DATA', 'false')

from ai_support_bot.app.navigation.query import navigation_target, without_device_purchase
from ai_support_bot.app.services import connection_data as cd
from ai_support_bot.app.services import settings_store
from ai_support_bot.app.services.emoji_style import unwrap
from ai_support_bot.app.services.response_rules import (
    AUTOPAY_OFF_ANSWER,
    CANCEL_REFUND_NOTE,
    COMPENSATION_ANSWER,
    NOTICE,
    OUTAGE_STEP,
    PAYMENT_TROUBLE_ANSWER,
    compensation_code_request,
    drop_repeated_auto_select,
    explicit_topic_switch,
    handoff_answer,
    long_outage,
    mandatory_handoff,
    repeated_reply,
    self_service_cancellation,
    starts_new_topic,
    wheel_reward_request,
)
from ai_support_bot.app.services.service_identity import renewal_request
from ai_support_bot.app.services.subscription_address import (
    NOT_ADDED,
    address_problem,
    link_answer,
    link_request,
    paid_claim,
)
from ai_support_bot.app.services.support_policy import SUPPORT_POLICY
from ai_support_bot.tests.test_connection_data import PANEL_ID, FakePanel, _device, _record, _user
from ai_support_bot.tests.test_live_review_fixes import flow  # noqa: F401  (fixture)

CODE = 'AbCd1234Efgh'
LINK = f'https://sub.slig.my/{CODE}'
LINK_2 = 'https://sub.slig.my/ZyXw9876Vuts'


def _sub(number=1, sub_id=101, link=LINK, status='active', until='15.12.2026', left=' (осталось 12 дн.)'):
    return (f'  • подписка №{number} (id={sub_id}), статус={status}, триал=нет, до {until}{left}, трафик=безлимит, '
            'устройств=5 (настроенный лимит, не количество подключённых), автоплатеж=выкл'
            + (f', ссылка={link}' if link else ''))


def _context(*subscriptions):
    return '\n'.join(['Telegram ID: 4242', 'Баланс: 0.00 ₽', 'Подписки:', *subscriptions])


ONE = _context(_sub())
TWO = _context(_sub(), _sub(number=2, sub_id=102, link=LINK_2))
EXPIRED = _context(_sub(status='expired', until='20.11.2026', left=' (истекла 13 дн. назад)'))
NONE = 'Telegram ID: 4242\nБаланс: 0.00 ₽\nПодписки: отсутствуют'

LINK_TEXT = (
    '🔑 Ваша ссылка подписки — нажмите на неё, она скопируется:\n'
    f'<code>{LINK}</code>\n'
    '1. Установите Happ или Incy, если ещё нет.\n'
    '2. Откройте приложение, нажмите «+» и добавьте подписку из буфера обмена.\n'
    '3. Выберите «Авто выбор» и подключитесь.\n'
    'Или откройте подписку по кнопке ниже и нажмите «Добавить в Happ» или «Добавить в INCY». '
    'Ссылку не нужно открывать в браузере — её добавляют в приложение.'
)
MY_SUBSCRIPTION = [[{'text': 'Моя подписка', 'url': LINK, 'style': 'primary'}]]


def _history(*pairs):
    return [SimpleNamespace(role=role, content=content) for role, content in pairs]


async def _send(agent_mod, Session, question, **kwargs):
    async with Session() as db:
        return await agent_mod.support_agent.generate_answer(db, 4242, question, **kwargs)


async def _state(agent_mod, Session):
    async with Session() as db:
        return dict((await agent_mod.crud.get_or_create_conversation(db, 4242)).support_state or {})


def _use(monkeypatch, agent_mod, context):
    monkeypatch.setattr(agent_mod, 'build_user_context', AsyncMock(return_value=context))


def _tool_reply(name):
    return {'content': None, 'tool_calls': [{'id': f'call-{name}', 'type': 'function',
                                            'function': {'name': name, 'arguments': '{}'}}]}


def _panel(monkeypatch, panel=None):
    """The Remnawave panel switched on, answered by a fake: no network."""
    cd.clear_cache()
    monkeypatch.setattr(cd, 'settings', SimpleNamespace(
        remnawave_enabled=True, REMNAWAVE_API_URL='https://panel.example.invalid/', REMNAWAVE_API_TOKEN='token',
    ))
    monkeypatch.setitem(settings_store._cache, 'CONNECTION_DATA_ENABLED', '1')
    panel = panel or FakePanel()
    monkeypatch.setattr(cd, '_get_json', panel)
    return panel


def _iso(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime('%Y-%m-%dT%H:%M:%SZ')


def _fetched(hours_ago: float) -> FakePanel:
    """The app fetched the subscription ``hours_ago``; one device, connected an hour before that."""
    now = datetime.now(UTC)
    return FakePanel(
        users={CODE: _user(online=_iso(now - timedelta(hours=hours_ago + 1)))},
        devices={PANEL_ID: {'total': 1, 'devices': [_device()]}},
        history={PANEL_ID: {'total': 1, 'records': [_record(_iso(now - timedelta(hours=hours_ago)))]}},
    )


NEVER_ADDED = FakePanel(
    users={CODE: _user(online=None, first=None, lifetime=0)},
    devices={PANEL_ID: {'total': 0, 'devices': []}},
    history={PANEL_ID: {'total': 0, 'records': []}},
)


# 1. The customer needs the link, not «Авто выбор» or a payment check ---------------------------------------------

LINK_PHRASES = [
    'Оплатил подписку, как активировать впн?',
    'Я не могу подключить ссылку',
    'у меня ссылка для подключения интернета не открывается',
    'здравствуйте, я оплатила 1 день, и потеряла ссылку на ключ, что мне делать?',
    'Купил подписку, как подключить?',
    'где взять ключ',
    'Где взять ссылку?',
    'Как вернуть ссылку подписки?',
]


@pytest.mark.parametrize('question', LINK_PHRASES)
def test_link_requests_are_recognised(question):
    assert link_request(question)


@pytest.mark.parametrize('question', [
    # a payment check
    'Оплатил, а подписка не продлилась',
    'Оплатила, деньги списались',
    'Оплатил, но не зачислилось',
    'Добрый день, купил подписку и почему то не пришла подписка',
    # a VPN failure without the link
    'VPN не работает',
    'Купил подписку, VPN не работает',
    'Оплатила подписку, но ничего не грузит',
    # other links, a reissue, a new phone, the link already in the app
    'Ссылка на оплату не открывается',
    'Скиньте ссылку на бота',
    'Как перевыпустить ссылку? Кто-то пользуется моей подпиской',
    'Дайте новую ссылку',
    'Купил новый телефон, как подключить?',
    'Добавил ссылку в Happ, но не подключается',
    'Где скачать Happ?',
    'Как подключить второе устройство?',
])
def test_other_questions_are_not_link_requests(question):
    assert not link_request(question)


def test_link_answer_for_one_subscription():
    answer = link_answer(ONE)
    assert answer.text == LINK_TEXT
    assert answer.links == (LINK,)


def test_link_answer_for_several_subscriptions_lists_each_without_a_button():
    answer = link_answer(TWO)
    assert 'Подписка №1: <code>https://sub.slig.my/AbCd1234Efgh</code>' in answer.text
    assert f'Подписка №2: <code>{LINK_2}</code>' in answer.text
    assert 'по кнопке ниже' not in answer.text
    assert 'Ссылку не нужно открывать в браузере' in answer.text
    assert len(answer.links) == 2


def test_link_answer_never_for_an_ended_or_missing_subscription():
    assert link_answer(EXPIRED) is None
    assert link_answer(NONE) is None


def test_link_answer_says_first_when_the_subscription_was_never_added():
    assert link_answer(ONE, not_added=True).text == NOT_ADDED + '\n' + LINK_TEXT


def test_the_old_host_in_the_data_is_shown_on_the_new_one():
    answer = link_answer(_context(_sub(link=f'https://connect.sligvpn.ru/{CODE}')))
    assert 'connect.sligvpn.ru' not in answer.text and f'<code>{LINK}</code>' in answer.text


@pytest.mark.asyncio
async def test_paid_how_to_activate_gets_the_link_not_a_payment_check(flow, monkeypatch):  # noqa: F811
    captured, agent_mod, Session = flow
    _use(monkeypatch, agent_mod, ONE)
    result = await _send(agent_mod, Session, 'Оплатил подписку, как активировать впн?')
    assert not captured['prompts']
    assert result['model'] == 'rules' and not result['escalate']
    assert unwrap(result['answer']) == 'Здравствуйте!\n\n' + LINK_TEXT
    assert result['buttons'] == MY_SUBSCRIPTION
    state = await _state(agent_mod, Session)
    assert state.get('issue') not in {'payment_activation', 'payment_missing'} and not state.get('renewal_verification')


@pytest.mark.asyncio
async def test_lost_link_after_a_payment_check_clears_the_sticky_flags(flow, monkeypatch):  # noqa: F811
    captured, agent_mod, Session = flow
    _use(monkeypatch, agent_mod, ONE)
    async with Session() as db:
        conversation = await agent_mod.crud.get_or_create_conversation(db, 4242)
        conversation.support_state = {'issue': 'payment_activation', 'renewal_verification': True}
        await db.commit()
    result = await _send(agent_mod, Session, 'здравствуйте, я оплатила 1 день, и потеряла ссылку на ключ, что мне делать?')
    assert result['model'] == 'rules' and not result['escalate']
    assert f'<code>{LINK}</code>' in result['answer']
    assert 'Где вы оплачивали' not in result['answer'] and 'чек' not in result['answer']
    assert (await _state(agent_mod, Session)).get('issue') == 'other'


@pytest.mark.asyncio
async def test_link_answer_goes_once_per_dialogue(flow, monkeypatch):  # noqa: F811
    captured, agent_mod, Session = flow
    _use(monkeypatch, agent_mod, ONE)
    first = await _send(agent_mod, Session, 'Я не могу подключить ссылку')
    assert first['model'] == 'rules'
    captured['reply'] = 'Что именно не получается: приложение не видит ссылку или ошибка при подключении?'
    second = await _send(agent_mod, Session, 'Я не могу подключить ссылку')
    assert captured['prompts'] and second['model'] != 'rules'
    assert 'Ваша ссылка подписки' not in second['answer']


@pytest.mark.asyncio
async def test_several_subscriptions_get_no_guessed_button(flow, monkeypatch):  # noqa: F811
    captured, agent_mod, Session = flow
    _use(monkeypatch, agent_mod, TWO)
    result = await _send(agent_mod, Session, 'Купил подписку, как подключить?')
    assert result['model'] == 'rules'
    assert LINK in result['answer'] and LINK_2 in result['answer']
    assert result['buttons'] == []


@pytest.mark.asyncio
@pytest.mark.parametrize('context', [EXPIRED, NONE])
async def test_no_working_subscription_no_link_answer(flow, monkeypatch, context):  # noqa: F811
    captured, agent_mod, Session = flow
    _use(monkeypatch, agent_mod, context)
    captured['reply'] = 'Подписки сейчас нет — оформить можно по кнопке ниже.'
    result = await _send(agent_mod, Session, 'где взять ключ')
    assert 'Ваша ссылка подписки' not in result['answer']


@pytest.mark.asyncio
async def test_a_money_dispute_keeps_its_handoff(flow, monkeypatch):  # noqa: F811
    captured, agent_mod, Session = flow
    _use(monkeypatch, agent_mod, ONE)
    result = await _send(agent_mod, Session, 'Не могу подключить ссылку, верните деньги')
    assert result['escalate'] and result['escalation_reason'] == 'refund'
    assert 'Ваша ссылка подписки' not in result['answer']


@pytest.mark.asyncio
async def test_never_added_subscription_is_said_first(flow, monkeypatch):  # noqa: F811
    captured, agent_mod, Session = flow
    _use(monkeypatch, agent_mod, ONE)
    _panel(monkeypatch, NEVER_ADDED)
    result = await _send(agent_mod, Session, 'Купил подписку, как подключить?')
    assert unwrap(result['answer']).startswith('Здравствуйте!\n\n' + NOT_ADDED + '\n🔑 Ваша ссылка подписки')


@pytest.mark.asyncio
@pytest.mark.parametrize('panel', [
    FakePanel(fail={'user'}),  # the panel does not answer
    _fetched(hours_ago=2),  # the app fetches the subscription: it was added
])
async def test_no_never_added_line_without_that_data(flow, monkeypatch, panel):  # noqa: F811
    captured, agent_mod, Session = flow
    _use(monkeypatch, agent_mod, ONE)
    _panel(monkeypatch, panel)
    result = await _send(agent_mod, Session, 'Купил подписку, как подключить?')
    assert NOT_ADDED not in result['answer']
    assert unwrap(result['answer']) == 'Здравствуйте!\n\n' + LINK_TEXT


# 2. Meaning, not keywords ---------------------------------------------------------------------------------------

NEW_PHONE = ('Здравствуйте, подскажите, как можно отвязать устройство от подписки, я новый телефон купил, а привязать '
             'не могу, т.к старый телефон привязан к подписке')


@pytest.mark.parametrize('question', [
    NEW_PHONE, 'Купила новый айфон, как перенести впн?', 'Купил ноутбук, как подключить?', 'Взял второй телефон',
])
def test_a_new_device_is_not_a_payment(question):
    from ai_support_bot.app.services.agent import _payment_claimed

    assert not _payment_claimed(question)
    assert not paid_claim(question)
    assert not link_request(question)


@pytest.mark.parametrize('question', [
    'Купил подписку, где ссылка?', 'Купил подписку на новый телефон, а дни не добавились',
    'Оплатил подписку, а VPN не работает',
])
def test_a_subscription_purchase_is_still_a_payment(question):
    from ai_support_bot.app.services.agent import _payment_claimed

    assert _payment_claimed(question)


def test_device_purchase_is_cut_out_but_the_rest_stays():
    assert 'купил' not in without_device_purchase('я новый телефон купил, а привязать не могу')
    assert 'купил подписку' in without_device_purchase('купил подписку на новый телефон')
    assert navigation_target('Купил новый телефон, как подключить?') == 'subscription_connect'  # a device to connect


@pytest.mark.asyncio
async def test_new_phone_question_is_not_turned_into_a_payment_check(flow, monkeypatch):  # noqa: F811
    captured, agent_mod, Session = flow
    _use(monkeypatch, agent_mod, ONE)
    reply = ('Удалите старый телефон: бот → Мои подписки → подписка → Устройства → Управление устройствами, '
             'затем подключите новый.')
    captured['responses'] = [_tool_reply('check_paid_access'), {'content': reply}]
    result = await _send(agent_mod, Session, NEW_PHONE)
    assert 'Управление устройствами' in result['answer']
    assert 'чек' not in result['answer'] and 'оплат' not in result['answer']
    state = await _state(agent_mod, Session)
    assert state.get('issue') != 'payment_activation'


@pytest.mark.parametrize('question', ['Здравствуйте, отключите автопродление', 'Выключите автоплатеж, пожалуйста',
                                      'Нужно отключить автопродление'])
def test_autopay_off_is_self_service(question):
    assert mandatory_handoff(question, []) is None
    assert self_service_cancellation(question) == AUTOPAY_OFF_ANSWER


@pytest.mark.parametrize('question', ['Хочу отменить подписку', 'Хочу отписаться', 'Отпишите меня'])
def test_cancelling_the_subscription_offers_a_refund_on_request(question):
    assert mandatory_handoff(question, []) is None
    assert self_service_cancellation(question) == AUTOPAY_OFF_ANSWER + '\n' + CANCEL_REFUND_NOTE


@pytest.mark.parametrize(('question', 'reason'), [
    ('Отключите автопродление, деньги уже списали', 'subscription_cancellation'),
    ('Отключите автопродление и верните деньги', 'subscription_cancellation'),
    ('Хочу отменить подписку и вернуть деньги', 'subscription_cancellation'),
    ('Прекратите списания', 'subscription_cancellation'),
    ('Не могу отменить подписку, деньги списывают', 'subscription_cancellation'),
    ('10₽ пришло автопродление, хотя мне не нужно', 'unwanted_renewal'),
])
def test_a_charge_or_a_refund_still_goes_to_the_team(question, reason):
    assert self_service_cancellation(question) is None
    assert mandatory_handoff(question, []) == reason


@pytest.mark.parametrize('question', [
    'Как отключить автопродление?',  # the navigation answers how-to questions
    'Не могу отключить автопродление',  # the steps did not work: the model looks into it
    'Не отключайте автопродление',
    'Не хочу отписываться',
    'Хочу отписаться от рассылки уведомлений',
])
def test_not_a_cancellation_request(question):
    assert self_service_cancellation(question) is None


@pytest.mark.asyncio
@pytest.mark.parametrize(('question', 'refund_note'), [
    ('Здравствуйте, отключите автопродление', False), ('Хочу отменить подписку', True), ('Хочу отписаться', True),
])
async def test_autopay_answer_in_the_flow(flow, monkeypatch, question, refund_note):  # noqa: F811
    captured, agent_mod, Session = flow
    _use(monkeypatch, agent_mod, ONE)
    result = await _send(agent_mod, Session, question)
    assert not captured['prompts']
    assert result['model'] == 'rules' and not result['escalate'] and result['escalation_reason'] is None
    assert 'Автоплатеж → Выключить' in result['answer']
    assert 'Подписка продолжит работать до конца оплаченного срока.' in result['answer']
    assert (CANCEL_REFUND_NOTE in result['answer']) is refund_note
    assert 'Передаю' not in result['answer']
    assert result['buttons'] == []


@pytest.mark.parametrize('question', [
    'Мне не нужно продлить, мне нужно перенести подписку', 'Не надо продлевать', 'Отключите продление',
    'Хочу отменить продление подписки',
])
def test_negated_or_cancelled_renewal_is_not_a_renewal(question):
    assert not renewal_request(question)


def test_transfer_instead_of_renewal_is_not_the_renewal_page():
    assert navigation_target('Мне не нужно продлить, мне нужно перенести подписку') != 'subscription_extend'
    assert navigation_target('Как продлить подписку?') == 'subscription_extend'
    assert renewal_request('Хочу продлить подписку')


@pytest.mark.asyncio
async def test_transfer_question_gets_no_renew_button(flow, monkeypatch):  # noqa: F811
    captured, agent_mod, Session = flow
    _use(monkeypatch, agent_mod, ONE)
    captured['reply'] = 'Подскажите, куда перенести подписку: на другое устройство или на другой аккаунт?'
    result = await _send(agent_mod, Session, 'Мне не нужно продлить, мне нужно перенести подписку')
    assert captured['prompts']
    assert 'Продлить можно по кнопке ниже' not in result['answer']
    assert all('Продлить' not in button['text'] for row in result['buttons'] for button in row)


COMPENSATION = ('дали промокод на 3 дня из-за перебоев в работе, но сообщение пропало, не могу посмотреть какой был код '
                'DAY что-то там вроде')


def test_compensation_code_is_not_the_wheel():
    assert compensation_code_request(COMPENSATION)
    assert mandatory_handoff(COMPENSATION, []) == 'compensation_code'
    assert handoff_answer('compensation_code', COMPENSATION) == COMPENSATION_ANSWER


@pytest.mark.parametrize('question', [
    'Промокод из колеса пропал, где он?',  # the wheel keeps its own answer
    'Как ввести промокод на 3 дня?',  # nothing lost: the navigation answers
    'Был сбой, VPN не работает',  # no code at all
])
def test_other_promo_and_outage_messages_are_not_compensation(question):
    assert not compensation_code_request(question)


@pytest.mark.asyncio
async def test_compensation_code_goes_to_the_team_without_the_wheel(flow, monkeypatch):  # noqa: F811
    captured, agent_mod, Session = flow
    wheel = Mock(side_effect=AssertionError('the wheel must not be read'))
    monkeypatch.setattr(agent_mod, 'wheel_reward_answer', wheel)
    result = await _send(agent_mod, Session, COMPENSATION)
    assert not captured['prompts']
    assert result['escalate'] and result['escalation_reason'] == 'compensation_code'
    assert COMPENSATION_ANSWER in result['answer']
    assert 'выигрыш' not in result['answer']


def test_admin_label_for_the_compensation_handoff():
    from pathlib import Path

    bot_source = (Path(__file__).resolve().parents[1] / 'app' / 'bot' / 'bot.py').read_text(encoding='utf-8')
    assert "'compensation_code':" in bot_source


# 3. «Мы сменили адрес подписки» ---------------------------------------------------------------------------------

def test_a_link_on_the_new_host_is_not_the_mailing():
    assert address_problem(f'{LINK} ругается на превышение устройств') is None
    assert address_problem(f'https://connect.sligvpn.ru/{CODE} не открывается') == 'news'


@pytest.mark.parametrize('question', [
    'не дает обновить подписки и в принципе не грузит',
    'Ошибка сертификата, не даёт обновить подписку',
    'Ошибка сертификата при обновлении подписки',
    'При обновлении пишет что связь с сервером отсутствует',
    'почему большинство у меня стоит N/A',
    'почти все сервера N/A',
    'не обновляет',
])
def test_more_refresh_failures_are_recognised(question):
    assert address_problem(question) == 'refresh'


@pytest.mark.parametrize('question', [
    'Связь с сервером отсутствует',  # not while refreshing: a server question
    'Ошибка сертификата',
    'на одном сервере N/A, остальные работают',
])
def test_refresh_lookalikes_stay_with_the_model(question):
    assert address_problem(question) is None


@pytest.mark.asyncio
async def test_new_link_with_a_device_limit_is_not_told_the_address_moved(flow, monkeypatch):  # noqa: F811
    captured, agent_mod, Session = flow
    _use(monkeypatch, agent_mod, ONE)
    captured['reply'] = 'Все места заняты: удалите старое устройство в боте.'
    result = await _send(agent_mod, Session, f'{LINK} ругается на превышение устройств')
    assert not captured['prompts']
    assert 'Устройства' in result['answer']
    assert 'сменили адрес' not in result['answer']


@pytest.mark.asyncio
async def test_refreshing_subscription_is_not_told_the_address_moved(flow, monkeypatch):  # noqa: F811
    captured, agent_mod, Session = flow
    _use(monkeypatch, agent_mod, ONE)
    _panel(monkeypatch, _fetched(hours_ago=1))
    captured['reply'] = 'Подписка обновлялась час назад. Что именно не открывается?'
    result = await _send(agent_mod, Session, 'Не обновляется подписка')
    assert captured['prompts'] and result['model'] != 'rules'
    assert 'сменили адрес' not in result['answer']
    assert '<connection_data>' in captured['prompts'][-1]


@pytest.mark.asyncio
async def test_old_fetch_still_gets_the_address_rule(flow, monkeypatch):  # noqa: F811
    captured, agent_mod, Session = flow
    _use(monkeypatch, agent_mod, ONE)
    _panel(monkeypatch, _fetched(hours_ago=30))
    result = await _send(agent_mod, Session, 'Не обновляется подписка')
    assert not captured['prompts']
    assert 'Мы сменили адрес подписки' in result['answer']


@pytest.mark.asyncio
async def test_the_mailing_gets_the_rule_even_with_a_fresh_fetch(flow, monkeypatch):  # noqa: F811
    captured, agent_mod, Session = flow
    _use(monkeypatch, agent_mod, ONE)
    _panel(monkeypatch, _fetched(hours_ago=1))
    result = await _send(agent_mod, Session, 'Пришла рассылка, что вы сменили адрес подписки, что делать?')
    assert 'Мы сменили адрес подписки' in result['answer']


# 4. The panel data gives one conclusion -------------------------------------------------------------------------

NOW = datetime(2026, 12, 3, 12, 0, tzinfo=UTC)


def _connection(online=None, connected=True, devices=1, limit=5, fetched=None, never_connected=False):
    user = _user(online=_iso(online) if online else None, limit=limit,
                 first=None if never_connected else '2026-11-01T10:00:00Z', lifetime=0 if never_connected else 1024)
    device_items = [_device(hwid=f'h{index}') for index in range(devices)]
    records = [_record(_iso(fetched))] if fetched else []
    return cd.parse_connection('1', user, {'total': devices, 'devices': device_items}, {'total': len(records), 'records': records})


def _finding(connection, question=''):
    block = cd.format_block([connection], now=NOW, devices_first=bool(question))
    return [line.strip(' •') for line in block.splitlines() if 'Вывод:' in line]


def test_conclusion_app_does_not_fetch_for_a_day():
    connection = _connection(online=NOW - timedelta(days=2), fetched=NOW - timedelta(hours=30))
    assert _finding(connection) == [cd.CONCLUSION_STALE]


def test_conclusion_app_fetched_before_the_move():
    moment = datetime(2026, 11, 23, 9, 0, tzinfo=UTC)
    connection = _connection(online=moment, fetched=moment)
    block = cd.format_block([connection], now=datetime(2026, 11, 23, 12, 0, tzinfo=UTC))
    assert 'Вывод: приложение не получает подписку — её нужно добавить заново по ссылке.' in block


def test_conclusion_never_added():
    assert _finding(_connection(devices=0, never_connected=True)) == [cd.CONCLUSION_NOT_ADDED]


def test_conclusion_all_places_taken():
    connection = _connection(online=NOW - timedelta(hours=2), devices=3, limit=3, fetched=NOW - timedelta(hours=1))
    assert _finding(connection) == [cd.CONCLUSION_FULL]


def test_device_question_puts_the_full_limit_first():
    connection = _connection(online=NOW - timedelta(days=3), devices=3, limit=3, fetched=NOW - timedelta(days=2))
    assert _finding(connection) == [cd.CONCLUSION_STALE]
    assert _finding(connection, question='превышено число устройств') == [cd.CONCLUSION_FULL]


def test_conclusion_connected_right_now():
    connection = _connection(online=NOW - timedelta(minutes=5), fetched=NOW - timedelta(hours=1))
    assert _finding(connection) == [cd.CONCLUSION_CONNECTED]


@pytest.mark.parametrize('connection', [
    _connection(online=NOW - timedelta(days=3), fetched=NOW - timedelta(hours=1)),
    _connection(never_connected=True, fetched=NOW - timedelta(hours=1)),
])
def test_conclusion_refreshes_but_does_not_connect(connection):
    assert _finding(connection) == [cd.CONCLUSION_NO_SERVERS]


def test_no_conclusion_without_a_clear_finding():
    connection = _connection(online=NOW - timedelta(minutes=40), fetched=NOW - timedelta(hours=1))
    assert _finding(connection) == []


def test_missing_panel_parts_are_not_read_as_never_added():
    connection = cd.parse_connection('1', _user(online=None, first=None, lifetime=0), None, None)
    assert not cd.not_added(connection)
    assert 'Вывод: подписка ещё не добавлена' not in cd.format_block([connection], now=NOW)


def test_each_subscription_gets_its_own_conclusion():
    first = _connection(devices=0, never_connected=True)
    second = cd.parse_connection('2', _user(online=_iso(NOW - timedelta(minutes=2))), {'total': 1, 'devices': [_device()]},
                                 {'total': 1, 'records': [_record(_iso(NOW - timedelta(hours=1)))]})
    block = cd.format_block([first, second], now=NOW)
    assert block.index(cd.CONCLUSION_NOT_ADDED) < block.index('Подписка №2:') < block.index(cd.CONCLUSION_CONNECTED)


def test_policy_tells_the_conclusion_first_and_where_devices_are_removed():
    rule = next(line for line in SUPPORT_POLICY.splitlines() if line.startswith('Данные подключения:'))
    assert 'Если в блоке есть «Вывод», первым делом скажи его клиенту своими словами.' in rule
    assert ('Удалить устройство можно только в боте (Мои подписки → подписка → Устройства → Управление устройствами) '
            'или в кабинете (подписка → Мои устройства) — не в Happ и не в Incy.') in rule
    assert rule.endswith('Нет блока — не выдумывай эти данные.')


@pytest.mark.asyncio
async def test_device_question_gets_the_conclusion_in_the_prompt(flow, monkeypatch):  # noqa: F811
    captured, agent_mod, Session = flow
    _use(monkeypatch, agent_mod, ONE)
    now = datetime.now(UTC)
    devices = [_device(hwid=f'h{index}') for index in range(5)]
    _panel(monkeypatch, FakePanel(
        users={CODE: _user(online=_iso(now - timedelta(hours=1)), limit=5)},
        devices={PANEL_ID: {'total': 5, 'devices': devices}},
        history={PANEL_ID: {'total': 1, 'records': [_record(_iso(now - timedelta(minutes=30)))]}},
    ))
    captured['reply'] = 'Все места заняты: удалите старое устройство в боте или кабинете.'
    result = await _send(agent_mod, Session, 'Пишет превышено число устройств')
    assert not captured['prompts']
    assert 'Занято: 5 из 5' in result['answer'] and 'Удалите' in result['answer']


# 5. A multi-day failure gets one round of steps first -----------------------------------------------------------

PAID_AHEAD = ('Добрый вечер, у меня впн оплачен еще на 60 дней вперед, но включая его, заходу в инсту или в телегу '
              'нечего не грузит')
SECOND_DAY = 'Второй день очень плохо работает впн'


@pytest.mark.parametrize('text', [PAID_AHEAD, 'Осталось 20 дней подписки, а ничего не грузит',
                                  'Купил 3 дня назад, не работает', 'Подписка оплачена на 30 дней, не работает',
                                  'Оплачено до 15.12, а VPN не подключается', 'У меня подписка 30 дней, VPN не работает',
                                  'Ещё 45 дней оплачено, а ничего не открывается'])
def test_the_paid_term_is_not_the_length_of_the_outage(text):
    assert not long_outage(text)


@pytest.mark.parametrize('text', [SECOND_DAY, 'Уже неделю не работает', 'Третий день не грузит',
                                  'Оплачено 60 дней, но уже 3 дня не работает', 'Подписка уже 3 дня не работает'])
def test_the_length_of_the_outage_is_recognised(text):
    assert long_outage(text)


@pytest.mark.parametrize('question', [PAID_AHEAD, SECOND_DAY])
def test_first_message_about_a_long_outage_is_not_handed_over(question):
    assert mandatory_handoff(question, []) is None


def test_everything_tried_still_goes_to_the_team():
    assert mandatory_handoff('уже неделю не работает, всё пробовал', []) == 'diagnostics_failed'
    assert handoff_answer('diagnostics_failed', 'уже неделю не работает, всё пробовал') == NOTICE


STEPS = _history(
    ('user', 'Впн не работает'),
    ('assistant', 'Выберите в приложении локацию «Авто выбор», перезапустите приложение и проверьте Wi-Fi и мобильную сеть.'),
)


def test_long_outage_after_our_steps_goes_to_the_team_without_repeating_auto_select():
    assert mandatory_handoff(SECOND_DAY, STEPS) == 'diagnostics_failed'
    assert handoff_answer('diagnostics_failed', SECOND_DAY, STEPS) == NOTICE
    # Without «Авто выбор» in the dialogue the quick step still comes with the handoff.
    assert handoff_answer('diagnostics_failed', SECOND_DAY) == NOTICE + '\n\n' + OUTAGE_STEP


@pytest.mark.asyncio
@pytest.mark.parametrize('question', [PAID_AHEAD, SECOND_DAY])
async def test_long_outage_gets_the_model_first_then_the_team(flow, monkeypatch, question):  # noqa: F811
    captured, agent_mod, Session = flow
    _use(monkeypatch, agent_mod, ONE)
    captured['reply'] = 'Выберите в приложении локацию «Авто выбор», перезапустите приложение и проверьте другую сеть.'
    first = await _send(agent_mod, Session, question)
    assert captured['prompts'] and not first['escalate']
    assert 'Передаю' not in first['answer']
    second = await _send(agent_mod, Session, 'не помогло')
    assert second['escalate'] and second['escalation_reason'] == 'diagnostics_failed'
    assert len(captured['prompts']) == 1


# 6. Repeats -------------------------------------------------------------------------------------------------------

AUTO_REPLY = _history(('user', 'Не работает'), ('assistant', 'Выберите в приложении локацию «Авто выбор» и переподключитесь.'))


def test_auto_select_does_not_open_the_next_answer_again():
    answer = ('Выберите «Авто выбор» и перезапустите приложение. Проверьте, открываются ли сайты на другой сети — '
              'например, через мобильный интернет вместо Wi-Fi.')
    assert drop_repeated_auto_select(answer, 'Не помогло, что ещё?', AUTO_REPLY) == (
        'Проверьте, открываются ли сайты на другой сети — например, через мобильный интернет вместо Wi-Fi.')
    # a question about «Авто выбор» itself, no previous advice, or nothing self-contained left keep the answer
    assert drop_repeated_auto_select(answer, 'Где найти авто выбор?', AUTO_REPLY) == answer
    assert drop_repeated_auto_select(answer, 'Не помогло', []) == answer
    short = 'Выберите «Авто выбор». Затем перезапустите приложение и устройство.'
    assert drop_repeated_auto_select(short, 'Не помогло', AUTO_REPLY) == short


@pytest.mark.asyncio
async def test_auto_select_is_not_repeated_by_the_model(flow, monkeypatch):  # noqa: F811
    captured, agent_mod, Session = flow
    _use(monkeypatch, agent_mod, ONE)
    captured['reply'] = 'Выберите в приложении локацию «Авто выбор» и переподключитесь.'
    await _send(agent_mod, Session, 'Не работает впн на телефоне')
    captured['reply'] = ('Выберите «Авто выбор». Какое приложение у вас: Happ или Incy? '
                         'И на какой сети не работает — Wi-Fi или мобильный интернет?')
    result = await _send(agent_mod, Session, 'Инстаграм не открывается')
    assert 'не начинай ответ с него снова' in captured['prompts'][-1]
    assert 'Авто выбор' not in result['answer']
    assert 'Какое приложение у вас: Happ или Incy?' in result['answer']


def test_policy_keeps_auto_select_from_repeating():
    rule = next(line for line in SUPPORT_POLICY.splitlines() if line.startswith('Сбой VPN'))
    assert 'Если в твоём прошлом ответе уже был совет «Авто выбор», не начинай с него снова' in rule
    assert 'на первое сообщение дай один круг шагов, а не передачу' in rule


BLANK = ('Похоже, страница не загрузилась. Откройте https://web.slig.app в обычном браузере (Safari или Chrome) и '
         'войдите через Telegram или по email.')


def test_nearly_the_same_reply_is_a_repeat():
    history = _history(('user', 'белый экран'), ('assistant', BLANK))
    assert repeated_reply(BLANK, 'опять белый экран', history)
    assert repeated_reply(BLANK.replace('Похоже, страница', 'Кажется, страница'), 'не открывается', history)
    # the client asked to repeat; a different answer; too short to judge
    assert not repeated_reply(BLANK, 'Повторите, пожалуйста', history)
    assert not repeated_reply('Пришлите скриншот ошибки, которую показывает приложение при подключении к серверу.', 'вот', history)
    assert not repeated_reply('Хорошо!', 'ок', _history(('assistant', 'Хорошо!')))


def test_only_the_last_two_replies_count():
    history = _history(('assistant', BLANK), ('user', '1'), ('assistant', 'Ответ номер два про оплату картой и СБП в боте сегодня'),
                       ('user', '2'), ('assistant', 'Третий ответ про сервер Германии и пинг в приложении Happ сейчас'))
    assert not repeated_reply(BLANK, 'опять', history)


@pytest.mark.asyncio
async def test_same_payment_trouble_answer_twice_goes_to_the_team(flow, monkeypatch):  # noqa: F811
    captured, agent_mod, Session = flow
    _use(monkeypatch, agent_mod, ONE)
    first = await _send(agent_mod, Session, 'Почему не могу оплатить?')
    assert PAYMENT_TROUBLE_ANSWER.split('\n')[0] in first['answer'] and not first['escalate']
    second = await _send(agent_mod, Session, 'Не могу оплатить')
    assert second['escalate'] and second['escalation_reason'] == 'repeated_answer'
    assert NOTICE in second['answer']


@pytest.mark.asyncio
async def test_same_blank_page_answer_twice_goes_to_the_team(flow, monkeypatch):  # noqa: F811
    captured, agent_mod, Session = flow
    _use(monkeypatch, agent_mod, ONE)
    first = await _send(agent_mod, Session, 'белый экран')
    assert 'в обычном браузере' in first['answer']
    second = await _send(agent_mod, Session, 'опять белый экран')
    assert second['escalate'] and second['escalation_reason'] == 'repeated_answer'


@pytest.mark.asyncio
async def test_same_model_answer_twice_goes_to_the_team(flow, monkeypatch):  # noqa: F811
    captured, agent_mod, Session = flow
    _use(monkeypatch, agent_mod, ONE)
    captured['reply'] = ('Откройте https://web.slig.app в обычном браузере, войдите через Telegram и откройте '
                         'раздел подписки — там будет кнопка оплаты.')
    first = await _send(agent_mod, Session, 'Где оплатить подписку на сайте?')
    assert not first['escalate']
    second = await _send(agent_mod, Session, 'Так где оплатить на сайте?')
    assert second['escalate'] and second['escalation_reason'] == 'repeated_answer'
    assert NOTICE in second['answer']


@pytest.mark.asyncio
async def test_acknowledgements_may_repeat(flow, monkeypatch):  # noqa: F811
    captured, agent_mod, Session = flow
    _use(monkeypatch, agent_mod, ONE)
    await _send(agent_mod, Session, 'Хорошо, сейчас попробую')
    second = await _send(agent_mod, Session, 'Ок, попробую ещё')
    assert not second['escalate']


@pytest.mark.parametrize('question', [
    'лучше передайте обращение на проверку', 'Передайте обращение', 'позовите оператора',
    'Переведите на оператора', 'Передайте на проверку, пожалуйста',
])
def test_explicit_request_to_pass_the_case_on(question):
    assert mandatory_handoff(question, []) == 'human'


@pytest.mark.parametrize('question', ['Не передавайте никому мои данные', 'Как передать подписку другу?'])
def test_other_passing_words_are_not_a_handoff(question):
    assert mandatory_handoff(question, []) != 'human'


# 7. Messages minutes apart are one conversation ------------------------------------------------------------------

TRIPLE = ['Я не могу подключить ссылку', 'Но я уже оплатила', 'у меня ссылка для подключения интернета не открывается']


@pytest.mark.parametrize('question', ['Другой вопрос: как продлить?', 'Ещё вопрос — как поменять почту?',
                                      'А теперь как продлить подписку?', 'Новая тема'])
def test_explicit_switch_markers(question):
    assert explicit_topic_switch(question)


@pytest.mark.parametrize('question', TRIPLE + ['А теперь не работает', 'И ещё не грузит ютуб'])
def test_no_explicit_switch(question):
    assert not explicit_topic_switch(question)


def test_the_triple_would_switch_topics_by_keywords_alone():
    # The old behaviour: «Но я уже оплатила» after a connection problem looked like a new (payment) topic.
    history = _history(('user', TRIPLE[0]), ('assistant', LINK_TEXT))
    assert starts_new_topic(TRIPLE[1], history, {'issue': 'other'})


@pytest.mark.asyncio
async def test_three_messages_a_minute_apart_stay_one_conversation(flow, monkeypatch):  # noqa: F811
    captured, agent_mod, Session = flow
    _use(monkeypatch, agent_mod, ONE)
    seen = []
    model = agent_mod.openai_client.chat_completion

    async def recording(messages, **kwargs):
        seen.append(messages)
        return await model(messages, **kwargs)

    monkeypatch.setattr(agent_mod.openai_client, 'chat_completion', recording)
    first = await _send(agent_mod, Session, TRIPLE[0])
    assert first['model'] == 'rules' and LINK in first['answer']
    captured['reply'] = 'Оплата видна, подписка активна. Ссылку нужно добавить в приложение, не открывать в браузере.'
    second = await _send(agent_mod, Session, TRIPLE[1])
    captured['reply'] = 'Откройте Happ, нажмите «+» и вставьте ссылку из буфера обмена.'
    third = await _send(agent_mod, Session, TRIPLE[2])
    assert first['conversation_id'] == second['conversation_id'] == third['conversation_id']
    contents = [message['content'] for message in seen[-1] if isinstance(message.get('content'), str)]
    assert TRIPLE[0] in contents and TRIPLE[1] in contents
    assert not third['answer'].startswith('Здравствуйте')


@pytest.mark.asyncio
async def test_explicit_switch_within_minutes_starts_a_new_conversation(flow, monkeypatch):  # noqa: F811
    captured, agent_mod, Session = flow
    _use(monkeypatch, agent_mod, ONE)
    captured['reply'] = 'Выберите «Авто выбор» и перезапустите приложение.'
    first = await _send(agent_mod, Session, 'VPN не работает на iPhone')
    second = await _send(agent_mod, Session, 'Ещё вопрос: как купить подписку?')
    assert second['conversation_id'] != first['conversation_id']


@pytest.mark.asyncio
async def test_a_new_topic_after_a_pause_starts_a_new_conversation(flow, monkeypatch):  # noqa: F811
    from sqlalchemy import update

    from ai_support_bot.app.db.models import Message

    captured, agent_mod, Session = flow
    _use(monkeypatch, agent_mod, ONE)
    captured['reply'] = 'Выберите «Авто выбор» и перезапустите приложение.'
    first = await _send(agent_mod, Session, 'VPN не работает на iPhone')
    async with Session() as db:
        await db.execute(update(Message).values(created_at=datetime.now(UTC) - timedelta(minutes=31)))
        await db.commit()
    second = await _send(agent_mod, Session, 'Как купить подписку?')
    assert second['conversation_id'] != first['conversation_id']


@pytest.mark.asyncio
async def test_a_new_topic_within_minutes_keeps_history_but_drops_the_payment_flow(flow, monkeypatch):  # noqa: F811
    captured, agent_mod, Session = flow
    _use(monkeypatch, agent_mod, ONE)
    captured['reply'] = 'Где вы оплачивали: на сайте или в Telegram-боте?'
    first = await _send(agent_mod, Session, 'Пополнил баланс, деньги не пришли')
    assert (await _state(agent_mod, Session)).get('issue') == 'payment_missing'
    captured['reply'] = 'Подойдут Happ и Incy.'
    second = await _send(agent_mod, Session, 'Как улучшить качество VPN?')
    assert second['conversation_id'] == first['conversation_id']
    assert (await _state(agent_mod, Session)).get('issue') == 'other'


def test_wheel_rule_ignores_the_compensation_phrase():
    assert not wheel_reward_request(COMPENSATION, [], {})
