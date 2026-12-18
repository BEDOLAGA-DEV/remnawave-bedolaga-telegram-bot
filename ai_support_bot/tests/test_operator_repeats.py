import pytest

from ai_support_bot.tests.test_agent_context_flow import flow  # noqa: F401


@pytest.mark.asyncio
async def test_operator_repeats_stay_with_team(flow):
    captured, agent, Session = flow
    async with Session() as db:
        ask = agent.support_agent.generate_answer
        assert (await ask(db, 4242, 'Дайте оператора'))['escalate']
        for question in ('Соедините меня с живым человеком!', 'Оператора, пожалуйста',
                         'Я уже 20 минут жду', 'Когда ответит оператор?', 'А когда ответят?', 'Сколько ещё ждать?', 'Жду ответа',
                         'Можно с оператором по этому же вопросу?', 'Я жду уже час', 'Оператор когда ответит?'):
            result = await ask(db, 4242, question)
            assert not result['escalate'], question
            assert result['escalation_reason'] is None
            assert 'уже у команды' in result['answer'], question
        assert not captured['prompts']


@pytest.mark.asyncio
@pytest.mark.parametrize('question', [
    'Жду, №123456', 'Ок, 499 ₽', 'Жду, ошибка 403', 'Жду, VPN перестал подключаться',
    'Дайте оператора, повторно списали деньги', 'Оператора, чек отправил на mail@example.com',
])
async def test_new_details_are_not_acknowledgements(flow, question, monkeypatch):
    _, agent, Session = flow
    original = agent.build_user_context

    async def context(telegram_id, **kwargs):
        return await original(telegram_id)

    monkeypatch.setattr(agent, 'build_user_context', context)
    async with Session() as db:
        ask = agent.support_agent.generate_answer
        assert (await ask(db, 4242, 'Дайте оператора'))['escalate']
        result = await ask(db, 4242, question)
        assert 'уже у команды' not in result['answer']
        if question.startswith('Дайте оператора'):
            assert result['escalate']
