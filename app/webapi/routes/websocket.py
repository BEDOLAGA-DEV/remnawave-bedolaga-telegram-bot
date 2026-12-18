from __future__ import annotations

import contextlib
import json

import structlog
from fastapi import APIRouter, WebSocket, WebSocketDisconnect
from fastapi.security import APIKeyHeader

from app.database.database import AsyncSessionLocal
from app.services.event_emitter import event_emitter
from app.services.web_api_token_service import web_api_token_service
from app.utils.websocket_errors import CLIENT_GONE_ERRORS, is_client_gone


logger = structlog.get_logger(__name__)

router = APIRouter()

api_key_header_scheme = APIKeyHeader(name='X-API-Key', auto_error=False)


#: Subprotocol for browsers, which cannot set headers on a WebSocket:
#: ``new WebSocket(url, ['bedolaga.api-key', token])``.
API_KEY_SUBPROTOCOL = 'bedolaga.api-key'


def extract_websocket_api_key(websocket: WebSocket) -> tuple[str | None, str | None]:
    """API key of the handshake and the subprotocol to accept.

    Taken from ``X-API-Key``, ``Authorization: Bearer`` or the subprotocol pair
    ``[API_KEY_SUBPROTOCOL, <key>]``. Never from the query string: URLs end up in
    proxy access logs.
    """
    headers = websocket.headers
    api_key = (headers.get('x-api-key') or '').strip()
    if api_key:
        return api_key, None
    scheme, _, credentials = (headers.get('authorization') or '').partition(' ')
    if scheme.lower() == 'bearer' and credentials.strip():
        return credentials.strip(), None
    offered = [p.strip() for p in (headers.get('sec-websocket-protocol') or '').split(',') if p.strip()]
    if API_KEY_SUBPROTOCOL in offered:
        candidates = [p for p in offered if p != API_KEY_SUBPROTOCOL]
        if len(candidates) == 1:
            return candidates[0], API_KEY_SUBPROTOCOL
    return None, None


async def verify_websocket_token(
    websocket: WebSocket,
    token: str | None = None,
) -> bool:
    """Проверить токен для WebSocket подключения."""
    if not token:
        return False

    async with AsyncSessionLocal() as db:
        try:
            webhook_token = await web_api_token_service.authenticate(
                db,
                token,
                remote_ip=websocket.client.host if websocket.client else None,
            )
            if webhook_token:
                logger.debug('WebSocket token authenticated successfully')
            else:
                logger.warning('WebSocket token authentication failed: token not found or invalid')
            return webhook_token is not None
        except Exception as error:
            logger.warning('WebSocket authentication error', error=error, exc_info=True)
            return False


async def _reject(websocket: WebSocket, reason: str) -> None:
    """Принять и сразу закрыть соединение с кодом отказа."""
    with contextlib.suppress(*CLIENT_GONE_ERRORS):
        await websocket.accept()
        await websocket.close(code=1008, reason=reason)


@router.websocket('/ws')
async def websocket_endpoint(websocket: WebSocket):
    """WebSocket endpoint для real-time обновлений."""
    client_host = websocket.client.host if websocket.client else 'unknown'
    logger.debug('WebSocket connection attempt from', client_host=client_host)

    # Сначала проверяем авторизацию ДО принятия соединения
    token, subprotocol = extract_websocket_api_key(websocket)

    if not token:
        if websocket.query_params.get('token') or websocket.query_params.get('api_key'):
            logger.warning(
                'WebSocket: API key in the query string is no longer accepted; send it in X-API-Key '
                'or as the bedolaga.api-key subprotocol',
                client_host=client_host,
            )
        logger.debug('WebSocket: No token provided from', client_host=client_host)
        await _reject(websocket, 'Unauthorized: No token provided')
        return

    if not await verify_websocket_token(websocket, token):
        logger.debug('WebSocket: Invalid token from', client_host=client_host)
        await _reject(websocket, 'Unauthorized: Invalid token')
        return

    # Только после успешной проверки принимаем соединение
    try:
        await websocket.accept(subprotocol=subprotocol)
        logger.debug('WebSocket connection accepted from', client_host=client_host)
    except Exception as e:
        # Клиент ушёл во время рукопожатия — это не авария приложения.
        if is_client_gone(e):
            logger.debug('WebSocket: client gone before accept', client_host=client_host)
            return
        logger.error('WebSocket: Failed to accept connection from', client_host=client_host, e=e)
        return

    # Регистрируем подключение
    event_emitter.register_websocket(websocket)

    try:
        # Отправляем приветственное сообщение
        await websocket.send_json(
            {
                'type': 'connection',
                'status': 'connected',
                'message': 'WebSocket connection established',
            }
        )

        # Обрабатываем входящие сообщения (ping/pong для keepalive)
        while True:
            try:
                data = await websocket.receive_text()
                message = json.loads(data)

                # Обработка ping
                if message.get('type') == 'ping':
                    await websocket.send_json({'type': 'pong'})
                # Можно добавить другие типы сообщений (подписки на конкретные события и т.д.)

            except json.JSONDecodeError:
                logger.warning('Invalid JSON received from WebSocket client')
            except WebSocketDisconnect:
                break
            except Exception as error:
                # Без выхода из цикла повторяющаяся ошибка чтения крутилась бы
                # вечно, забивая журнал одним и тем же сообщением.
                if not is_client_gone(error):
                    logger.exception('Error processing WebSocket message', error=error)
                break

    except WebSocketDisconnect:
        logger.debug('WebSocket client disconnected')
    except Exception as error:
        if is_client_gone(error):
            logger.debug('WebSocket: client gone')
        else:
            logger.exception('WebSocket error', error=error)
    finally:
        # Отменяем регистрацию при отключении
        event_emitter.unregister_websocket(websocket)
