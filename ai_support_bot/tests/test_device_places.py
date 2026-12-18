from unittest.mock import AsyncMock

import pytest

from ai_support_bot.tests.test_agent_context_flow import flow  # noqa: F401
from ai_support_bot.app.services import connection_data as cd


@pytest.mark.asyncio
@pytest.mark.parametrize('query,counts,expected', [
    ('Сколько у меня занято мест и сколько свободно?', [0], ['Занято: 0 из 5', 'Свободно: 5']),
    ('Сколько устройств у меня подключено?', [2], ['Занято: 2 из 5', 'Свободно: 3']),
    ('Превышен лимит устройств, что делать?', [5], ['Занято: 5 из 5', 'Свободно: 0', 'Удалите']),
    ('Превышен лимит устройств', [2], ['Занято: 2 из 5', 'Свободно: 3']),
    ('Сколько мест осталось?', [None], ['Не удалось']),
    ('Сколько свободных мест?', [0, 5], ['№1', '№2', 'Свободно: 5', 'Свободно: 0']),
    ('Сколько свободно мест?', [2, None], ['№1', '№2', 'Свободно: 3', 'Не удалось']),
    ('Сколько мест занято?', [6], ['Занято: 6 из 5', 'Свободно: 0']),
])
async def test_places(flow, monkeypatch, query, counts, expected):
    captured, agent, session = flow
    async def context(*args, **kwargs):
        return 'Подписки:\n' + '\n'.join(
            f'  • подписка №{i} (id={i}), статус=active, триал=нет, до 31.12.2099, устройств=5, ссылка=https://sub.slig.my/DEMO_ONLY_0{i}'
            for i in range(1, len(counts)+1))
    monkeypatch.setattr(agent, 'build_user_context', context)
    monkeypatch.setattr(cd, 'enabled', lambda: True)
    panel = AsyncMock(return_value=[cd.Connection(str(i), None, None, 5, (), n, None)
                                  for i, n in enumerate(counts, 1) if n is not None])
    monkeypatch.setattr(cd, 'read_connections', panel)
    async with session() as db:
        result = await agent.support_agent.generate_answer(db, 4242, query)
    answer = result['answer']
    assert not captured['prompts'] and not result['escalate']
    assert all(s in answer for s in expected), answer
    assert 'Мои подписки' in answer and 'Устройства' in answer
    assert result['buttons'][0][0]['text'] == 'Мои устройства'
    assert len(answer) < 260
    if counts == [2]:
        assert 'Удалите' not in answer
    panel.assert_awaited_once()
