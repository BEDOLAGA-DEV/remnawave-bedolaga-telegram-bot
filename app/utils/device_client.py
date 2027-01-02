"""Название VPN-приложения из User-Agent, который панель хранит у HWID-устройства."""

from __future__ import annotations

import re
from typing import Any


_MAX_LENGTH = 64

# «Happ/4.12.0/ios/…», «FlClash X/v0.3.2 Platform/windows», «v2raytun/ios»:
# имя — до первого слэша, версия — только если следующий сегмент начинается с цифры.
_CLIENT_RE = re.compile(r'^(?P<name>[^/;()]+)(?:/v?(?P<version>\d[\w.+-]*))?')

# Клиенты, которые представляются не так, как называются в магазинах.
_DISPLAY_NAMES = {'v2raytun': 'v2RayTun'}


def parse_client_app(user_agent: Any) -> str | None:
    """Вернуть «Happ 4.12.0» или ``None``, если приложение не определить.

    Сырой User-Agent наружу не отдаём: в нём бывают идентификаторы установки.
    """
    if not isinstance(user_agent, str):
        return None
    match = _CLIENT_RE.match(user_agent.strip())
    if not match:
        return None
    name = match['name'].strip()
    if not name:
        return None
    name = _DISPLAY_NAMES.get(name.lower(), name)
    version = match['version']
    return (f'{name} {version}' if version else name)[:_MAX_LENGTH]
