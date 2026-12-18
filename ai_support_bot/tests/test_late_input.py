import asyncio
from unittest.mock import AsyncMock
from types import SimpleNamespace
import pytest
from ai_support_bot.app.bot import bot as b
from ai_support_bot.app.bot import message_queue as mq
from ai_support_bot.tests.test_bot_escalation_delivery import FakeMessage, _patch_settings
from ai_support_bot.tests.test_agent_context_flow import flow  # noqa: F401
from sqlalchemy import text


@pytest.mark.asyncio
async def test_one_persisted_pair(flow, monkeypatch):
    captured, agent, session = flow
    queue = mq.MessageQueue(quiet_seconds=0, max_wait=0)
    monkeypatch.setattr(b, '_message_queue', queue)
    monkeypatch.setattr(b, '_processed_updates', {})
    monkeypatch.setattr(b, 'AsyncSessionLocal', session)
    monkeypatch.setitem(b.settings_store._cache, 'THROTTLE_SECONDS', '0')
    started, release = asyncio.Event(), asyncio.Event()
    original = agent.openai_client.chat_completion
    async def slow(*args, **kwargs):
        started.set()
        await release.wait()
        return await original(*args, **kwargs)
    monkeypatch.setattr(agent.openai_client, 'chat_completion', slow)
    a = FakeMessage(4242, 'Почему медленно загружаются страницы?', 31)
    z = FakeMessage(4242, 'На телефоне', 32)
    task = asyncio.create_task(b.queue_message(a))
    await asyncio.wait_for(started.wait(), 3)
    later = asyncio.create_task(b.queue_message(z))
    async def queued():
        while not any(state.entries for state in queue._states.values()):
            await asyncio.sleep(0)
    await asyncio.wait_for(queued(), 2)
    release.set()
    await asyncio.wait_for(asyncio.gather(task, later), 5)
    async with session() as db:
        records = (await db.execute(text('SELECT role, content FROM messages ORDER BY id'))).all()
    assert [row.role for row in records] == ['user', 'assistant']
    assert records[0].content == a.text + '\n' + z.text
    assert not a.answers and len(z.answers) == 1


@pytest.mark.asyncio
async def test_delivery_receipt(monkeypatch):
    msg = FakeMessage(4242, 'private', 31)
    msg.answer = AsyncMock(return_value=SimpleNamespace(message_id=33))
    from unittest.mock import Mock
    log = Mock()
    monkeypatch.setattr(b.logger, 'info', log)
    assert await b._answer_safely(msg, 'private')
    log.assert_called_once_with('Telegram reply accepted', request_id=31, response_id=33, chars=7)


@pytest.mark.asyncio
@pytest.mark.parametrize('photo', [True, False])
async def test_late_input(monkeypatch, photo):
    _patch_settings(monkeypatch, {'VISION_ENABLED': 1})
    monkeypatch.setattr(b, '_message_queue', mq.MessageQueue(quiet_seconds=0, max_wait=0))
    monkeypatch.setattr(b, '_processed_updates', {})
    monkeypatch.setattr(b, '_download_image_data_url', AsyncMock(return_value='data:test'))
    started, release = asyncio.Event(), asyncio.Event()
    calls = []
    async def generate(db, uid, question, image_url=None, **kw):
        calls.append((question, image_url))
        if len(calls) == 1:
            started.set()
            await release.wait()
        mq.check_late_input()
        return {'answer': 'ответ', 'escalate': False}
    monkeypatch.setattr(b.support_agent, 'generate_answer', generate)
    first = FakeMessage(42, 'Не работает', 1)
    second = FakeMessage(42, '' if photo else 'на телефоне', 2)
    if photo:
        second.photo = [SimpleNamespace(file_id='test')]
    t = asyncio.create_task(b.queue_message(first))
    await asyncio.wait_for(started.wait(), 2)
    u = asyncio.create_task(b.queue_message(second))
    await asyncio.sleep(0)
    release.set()
    await asyncio.wait_for(asyncio.gather(t, u), 2)
    assert first.answers == [] and second.answers == ['ответ']
    assert calls[-1] == (('Не работает', 'data:test') if photo else ('Не работает\nна телефоне', None))
    assert not b._message_queue._states
