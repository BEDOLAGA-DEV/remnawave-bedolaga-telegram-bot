import asyncio
from unittest.mock import AsyncMock

from ai_support_bot.app.services import server_status as s, alerting


def test_nodes_failure_alert(monkeypatch):
    warn = AsyncMock()
    monkeypatch.setattr(alerting, 'alert_admins', warn)
    monkeypatch.setattr(s, '_xray_configured', lambda: False)
    monkeypatch.setattr(s, '_remnawave_configured', lambda: True)
    monkeypatch.setattr(s, '_load_nodes', AsyncMock(side_effect=[TimeoutError(), [], TimeoutError(), TimeoutError(), TimeoutError(), TimeoutError()]))
    monkeypatch.setattr(s, '_node_failures', 0, raising=False)
    monkeypatch.setattr(s, '_cache', type(s._cache)())
    async def run():
        for _ in range(4):
            await s._collect()
        warn.assert_not_called()
        for _ in range(2):
            await s._collect()
    asyncio.run(run())
    warn.assert_awaited_once()
