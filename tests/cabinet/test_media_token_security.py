"""Security: media download requires a valid, unexpired, file-bound signed token.

A leaked raw Telegram file_id must not be downloadable on its own — the URL is
signed (HMAC over file_id+exp with the cabinet JWT secret) and expires. Tokens
are minted only inside authenticated, owner-scoped ticket responses.
"""

from __future__ import annotations

import time

import pytest
from fastapi import HTTPException, status

from app.cabinet.routes.media import (
    MEDIA_DOWNLOAD_PURPOSE,
    _media_signature,
    _verify_media_token,
    download_media,
    make_media_token,
)


FID = 'BAADAgADabcdef_-1234567890'
OTHER = 'BQADdifferent_-9876543210zy'
P = MEDIA_DOWNLOAD_PURPOSE


def test_token_roundtrip() -> None:
    assert _verify_media_token(FID, make_media_token(FID, purpose=P), purpose=P) is True


def test_token_is_bound_to_file_id() -> None:
    assert _verify_media_token(OTHER, make_media_token(FID, purpose=P), purpose=P) is False


def test_token_rejects_tampered_and_garbage() -> None:
    tok = make_media_token(FID, purpose=P)
    exp, _, sig = tok.partition('.')
    assert _verify_media_token(FID, f'{exp}.{sig[:-1]}{"0" if sig[-1] != "0" else "1"}', purpose=P) is False
    assert _verify_media_token(FID, '', purpose=P) is False
    assert _verify_media_token(FID, 'notatoken', purpose=P) is False


def test_token_rejects_expired() -> None:
    exp = int(time.time()) - 10
    assert _verify_media_token(FID, f'{exp}.{_media_signature(FID, exp, purpose=P)}', purpose=P) is False


@pytest.mark.asyncio
async def test_download_rejects_missing_token() -> None:
    # No token -> 404 before the bot is ever touched (the open-proxy is closed).
    with pytest.raises(HTTPException) as exc:
        await download_media(file_id=FID, token='')
    assert exc.value.status_code == status.HTTP_404_NOT_FOUND


def test_token_lifetime_can_be_shortened() -> None:
    tok = make_media_token(FID, purpose=P, ttl_seconds=300)
    assert int(tok.split('.')[0]) - time.time() <= 300
    assert _verify_media_token(FID, tok, purpose=P) is True
    assert _verify_media_token(FID, make_media_token(FID, purpose=P, ttl_seconds=-1), purpose=P) is False


def test_signed_media_url_is_https_behind_proxy() -> None:
    from types import SimpleNamespace

    from starlette.datastructures import URL, Headers

    from app.cabinet.routes.media import _build_media_url

    internal = URL(f'http://remnawave_bot:8080/cabinet/media/{FID}')
    request = SimpleNamespace(
        url_for=lambda name, **params: internal,
        url=internal,
        headers=Headers({'x-forwarded-proto': 'https', 'host': 'api.example.com'}),
    )
    assert _build_media_url(request, FID).startswith(f'https://api.example.com/cabinet/media/{FID}?token=')
