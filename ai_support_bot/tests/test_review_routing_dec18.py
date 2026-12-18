from types import SimpleNamespace

import pytest

from ai_support_bot.app.services import response_rules as rules
from ai_support_bot.tests.test_agent_context_flow import flow  # noqa: F401


@pytest.mark.parametrize('question', ['Где мой промокод?', 'Потерял промокод, пришлите снова'])
def test_promo_source(question):
    history = [SimpleNamespace(role='assistant', content='Вы выиграли код в колесе?')]
    assert not rules.wheel_reward_request(question, history, {'issue': 'wheel_reward'})
    assert 'откуда' in rules.first_issue_answer(question, history, {}).lower()


def test_error_screenshot_next_turn():
    history = [SimpleNamespace(role='user', content='Не могу оплатить продление'),
               SimpleNamespace(role='assistant', content=rules.PAYMENT_TROUBLE_ANSWER)]
    assert 'списание' in rules.first_issue_answer('[изображение]', history, {}, has_image=True)
    assert not rules.first_issue_answer('Деньги списали', history, {}, has_image=True)


@pytest.mark.parametrize('question', [
    'Работает обход белых списков? Мне нужен рабочий вариант, иначе отменю подписку',
    'Мне нужен список стран, но не нужно автопродление',
    'Мне нужен ответ, за что списали деньги?',
])
def test_lists_not_unwanted_charges(question):
    assert not rules.unwanted_renewal(question)


def test_actual_prize():
    assert rules.wheel_reward_request('Выиграл промокод, не успел скопировать', [], {})
    assert rules.first_issue_answer('Как вводить промокод?', [], {}) is None


@pytest.mark.parametrize('suffix', ['', ', деньги не списались', ' без списания'])
def test_renewal_error_image(suffix):
    q = 'Не могу оплатить продление' + suffix
    assert rules.first_issue_answer(q, [], {}, has_image=True) == rules.PAYMENT_TROUBLE_ANSWER
    assert not rules.payment_trouble(q + ', но деньги списали')


@pytest.mark.parametrize('q', ['что с впн? очень нестабильно работает', 'Оплатила услугу VPN не работает'])
def test_diagnose_first(q):
    assert rules.mandatory_handoff(q, []) is None
    assert rules.starts_technical_issue(q)
    assert not rules.paid_access_request(q)
    answer = rules.first_issue_answer(q, [], {})
    assert 'Авто выбор' in answer
    assert rules.basic_steps_given(answer)
    assert not rules.first_issue_answer(q, [SimpleNamespace(role='assistant', content=answer)], {})


@pytest.mark.parametrize('suffix', [', верните деньги', ', платеж не зачислен', ', подписка не продлилась'])
def test_payment_exceptions(suffix):
    assert rules.first_issue_answer('Оплатила услугу VPN не работает' + suffix, [], {}) is None


@pytest.mark.asyncio
@pytest.mark.parametrize('question, expected, image', [
    ('Где мой промокод?', 'откуда', None),
    ('Потерял промокод, пришлите снова', 'откуда', None),
    ('Не могу оплатить продление', 'браузере', 'https://example.org/error.png'),
    ('что с впн? очень нестабильно работает', 'сервер', None),
    ('Оплатила услугу VPN не работает', 'сервер', None),
])
async def test_direct_route(flow, question, expected, image):
    _, agent, session = flow
    async with session() as db:
        result = await agent.support_agent.generate_answer(db, 4242, question, image_url=image)
    assert not result['escalate']
    assert expected in result['answer'].lower()
