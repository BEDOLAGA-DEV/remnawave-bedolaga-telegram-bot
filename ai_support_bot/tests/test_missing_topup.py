from types import SimpleNamespace

import pytest

from ai_support_bot.tests.test_agent_context_flow import flow  # noqa: F401
from ai_support_bot.app.services.dialogue_tools import capture_payment_details
from ai_support_bot.app.services.response_rules import (
    NOTICE,
    cannot_provide_payment_details,
    is_payment_missing,
    payment_next_step,
)


@pytest.mark.asyncio
@pytest.mark.parametrize('details', ['Сумма 500 ₽, сегодня в 19:14', 'Чека нет', 'Не могу картинку отправить, операция на 500 ₽, минут 20 назад'])
async def test_topup_escalation_end_to_end(flow, details):
    _, agent, session = flow
    async with session() as db:
        ask = agent.support_agent.generate_answer
        await ask(db, 4242, 'Пополнил баланс, деньги списались, но на баланс ничего не пришло')
        result = await ask(db, 4242, details)
        assert result['escalate'] and result['escalation_reason'] == 'payment_review'
        assert not result.get('buttons')
        identical = await ask(db, 4242, details)
        assert not identical['escalate']
        wait = await ask(db, 4242, 'Хорошо, жду')
        assert not wait['escalate']



@pytest.mark.parametrize('question', [
    'Пополнил баланс, деньги так и не пришли',
    'Пополнил баланс на 500 ₽, деньги списались, а в кабинете баланс так и остался 0.',
    'Пополнил баланс, деньги с карты ушли, а в аккаунте по-прежнему 0.',
    'Не зачислили пополнение баланса',
    'Пополнил баланс, но деньги не дошли',
    'Пополнил баланс, а денег нет',
    'Пополнял баланс, ничего не пришло',
    'На баланс не зачислились деньги',
    'Деньги на баланс не поступили',
    'Пополнил баланс, но он не изменился',
    'Списали деньги, а на баланс ничего не пришло',
])
def test_missing_topup_then_text_details(question):
    assert is_payment_missing(question)
    state = {'issue': 'payment_missing'}
    capture_payment_details('500 руб в 17:34, номер операции 123456789', state)
    assert payment_next_step(state) == (NOTICE, True)


@pytest.mark.parametrize('question', [
    'Сколько стоит подписка? Пополнить баланс на 500 руб?',
    'Пополнил баланс, подписка не продлилась',
    'Не могу пополнить баланс',
    'Пополнил баланс, не пришёл чек',
    'Пополнил баланс, но VPN не работает',
    'Почему баланс не обновился после списания за подписку?',
    'Сколько стоит тариф, если баланс не изменился?',
    'Не пришёл код на почту',
])
def test_other_cases(question):
    assert not is_payment_missing(question)


@pytest.mark.parametrize('reply', ['Чека нет', 'Чек не могу отправить', 'Не получается прикрепить чек',
                                   'Выписку прислать не могу', 'Не могу его отправить'])
def test_receipt_unavailable_after_topup(reply):
    history = [SimpleNamespace(role='user', content='Деньги на баланс не поступили'),
               SimpleNamespace(role='assistant', content='Пришлите чек или выписку')]
    assert cannot_provide_payment_details(reply, history)


def test_text_details_across_messages_without_operation_id():
    state = {'issue': 'payment_missing'}
    capture_payment_details('500 ₽', state)
    assert not payment_next_step(state)[1]
    capture_payment_details('сегодня в 15:32 по СБП', state)
    assert payment_next_step(state) == (NOTICE, True)
    assert not payment_next_step(dict(state, issue='payment_activation'))[1]


def test_unrelated_context_is_not_a_receipt_refusal():
    assert not cannot_provide_payment_details('Не могу его отправить', [])
    assert not cannot_provide_payment_details('Чека нет', [SimpleNamespace(role='user', content='Сколько стоит год?')])

