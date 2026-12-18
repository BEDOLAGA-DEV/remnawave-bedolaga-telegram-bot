import pytest

from ai_support_bot.tests.test_live_review_fixes import _ask, flow  # noqa: F401

pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize('question', [
    'I want to talk to a real person, please',
    'Не хочу общаться с ботом', 'Позовите админа',
    'Реального человека!', 'Можно настоящего специалиста?', 'Живого оператора пожалуйста',
    'В Happ нет Устройств, дайте реального человека', 'Хочу общаться с живым человеком',
])
async def test_human_first(flow, question):
    captured, agent, session = flow
    result = await _ask(agent, session, question)
    assert result['escalate'] and result['escalation_reason'] == 'human'
    assert not captured['prompts']


async def test_empty_account_retry(flow):
    captured, agent, session = flow
    first = await _ask(agent, session, 'При входе попадаю в новый пустой аккаунт')
    assert not first['escalate']
    second = await _ask(agent, session, 'Зашёл снова, опять новый аккаунт без подписки')
    assert second['escalate'] and second['escalation_reason'] == 'account_mismatch'


async def test_missing_devices(flow):
    captured, agent, session = flow
    result = await _ask(agent, session, 'В Happ нет раздела «Устройства»')
    assert not result['escalate']
    text = result['answer'].lower()
    assert 'кабинет' in text and 'бот' in text and 'устройства' in text
    assert 'happ' not in text and not captured['prompts']


@pytest.mark.parametrize('question, fragment', [
    ('Incy APK', 'llc.itdev.incy'), ('Потерял промокод', 'откуда'),
    ('В Happ нет такой вкладки', 'кабинет'),
])
async def test_priority_integrations(flow, question, fragment):
    captured, agent, session = flow
    if 'вкладки' in question:
        captured['reply'] = 'Откройте раздел «Устройства».'
        await _ask(agent, session, 'Как убрать старый телефон из списка?')
        captured['prompts'].clear()
    result = await _ask(agent, session, question)
    assert fragment in result['answer'].lower()
    assert not captured['prompts']


async def test_not_a_bot(flow):
    _, agent, session = flow
    result = await _ask(agent, session, 'Не хочу общаться с ботом, дайте реального человека')
    assert result['escalation_reason'] == 'human'

