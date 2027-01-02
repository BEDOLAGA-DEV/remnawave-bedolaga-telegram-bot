import json
from unittest.mock import AsyncMock, MagicMock

import pytest
import pytest_asyncio
from aiogram import Bot
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.client.telegram import TelegramAPIServer
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import InputMediaPhoto
from aiohttp import web

from app.config import settings
from app.services import startup_notification_service as startup
from app.utils import rich_admin, rich_menu, rich_notify
from tests.services.test_startup_notification_summary import _stats
from tests.utils.test_rich_menu import (
    DummyTexts,
    _make_callback,
    _make_keyboard,
    _make_user,
    _patch_content_sources,
)


@pytest.fixture(autouse=True)
def rich_config(monkeypatch):
    monkeypatch.setattr(settings, 'ADMIN_NOTIFICATIONS_RICH_ENABLED', True)
    monkeypatch.setattr(settings, 'MAIN_MENU_RICH_ENABLED', True)
    monkeypatch.setattr(settings, 'MAIN_MENU_RICH_INLINE_BUTTONS', False)
    monkeypatch.setattr(settings, 'USER_NOTIFICATIONS_RICH_ENABLED', True)
    monkeypatch.setattr(settings, 'MAIN_MENU_LIVE_ENABLED', False)
    rich_admin._reset_rich_admin_availability()
    rich_menu._reset_rich_menu_availability()
    yield
    rich_admin._reset_rich_admin_availability()
    rich_menu._reset_rich_menu_availability()


@pytest.mark.asyncio
@pytest.mark.parametrize('surface', ['startup', 'menu', 'notification'])
async def test_outgoing_rich_images_have_referenced_media(surface, monkeypatch):
    url = 'https://logo.example/image.png?v=1&format=png'
    monkeypatch.setattr(rich_menu, '_resolve_rich_logo_url', lambda: url)
    monkeypatch.setattr(rich_notify, '_resolve_rich_logo_url', lambda: url)
    if surface == 'menu':
        message = rich_menu._input_rich_message(f'<img src="{url.replace("&", "&amp;")}"/><p>Body</p>', 'fa')
        assert message.is_rtl is True
    else:
        bot = AsyncMock()
        if surface == 'startup':
            assert await rich_admin.try_send_rich_admin_message(bot, -100123, startup.render_startup_rich(_stats()))
        else:
            assert await rich_notify.try_send_rich_notification(bot, 123, 'Body', with_logo=True)
        message = bot.send_rich_message.await_args.kwargs['rich_message']
    assert message.media and len(message.media) == 1
    media = message.media[0]
    assert isinstance(media.media, InputMediaPhoto)
    assert media.media.media == url
    assert f'tg://photo?id={media.id}' in message.html
    assert 'src="https://' not in message.html
    assert message.skip_entity_detection is True


@pytest_asyncio.fixture
async def bot_api_server():
    requests = []

    async def receive(request):
        data = dict(await request.post())
        data['_method'] = request.path.rsplit('/', 1)[-1]
        requests.append(data)
        rich = json.loads(data['rich_message'])
        media = rich.get('media') or []
        # Enforce the documented Telegram media contract at the actual SDK HTTP boundary.
        links = {'photo': 'photo', 'animation': 'video', 'video': 'video'}
        if not media or any(
            item['media']['type'] not in links
            or f'tg://{links[item["media"]["type"]]}?id={item["id"]}' not in rich['html']
            for item in media
        ):
            return web.json_response(
                {'ok': False, 'error_code': 400, 'description': 'Bad Request: missing rich media reference'},
                status=400,
            )
        return web.json_response(
            {
                'ok': True,
                'result': {
                    'message_id': 1,
                    'date': 1,
                    'chat': {'id': -100123, 'type': 'supergroup', 'title': 'Local test'},
                },
            }
        )

    app = web.Application()
    app.router.add_post('/bot{token}/sendRichMessage', receive)
    app.router.add_post('/bot{token}/editMessageText', receive)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, '127.0.0.1', 0)
    try:
        await site.start()
        host, port = runner.addresses[0]
        yield f'http://{host}:{port}', requests
    finally:
        await runner.cleanup()


@pytest.mark.asyncio
async def test_startup_logo_crosses_real_sdk_http_boundary(bot_api_server, monkeypatch):
    base, requests = bot_api_server
    logo = 'https://logo.example/logo.png?v=123&size=full'
    monkeypatch.setattr(rich_menu, '_resolve_rich_logo_url', lambda: logo)
    session = AiohttpSession(api=TelegramAPIServer.from_base(base))
    bot = Bot(token='123456:local-test', session=session)
    try:
        service = startup.StartupNotificationService(bot)
        service.enabled = True
        service.chat_id = -100123
        service.topic_id = 7
        monkeypatch.setattr(service, '_collect_stats', AsyncMock(return_value=_stats()))
        sent = await service.send_startup_notification()
        assert sent is True
        assert len(requests) == 1
        payload = requests[0]
        assert payload['message_thread_id'] == '7'
        rich = json.loads(payload['rich_message'])
        assert rich['media'][0]['media']['type'] == 'photo'
        assert rich['media'][0]['media']['media'] == logo
        assert f'tg://photo?id={rich["media"][0]["id"]}' in rich['html']
        assert 'v4.14.0' in rich['html']
    finally:
        await bot.session.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('ext', 'kind', 'scheme'),
    [('png', 'photo', 'photo'), ('GIF', 'animation', 'video'), ('mp4', 'video', 'video')],
)
async def test_menu_send_and_edit_over_http(bot_api_server, monkeypatch, ext, kind, scheme):
    base, calls = bot_api_server
    url = f'https://cdn.example.org/logo.{ext}?v=7&sig=a%2Bb'
    _patch_content_sources(monkeypatch)
    monkeypatch.setattr(type(settings), 'is_multi_tariff_enabled', lambda self: False)
    monkeypatch.setattr(settings, 'MAIN_MENU_RICH_LOGO_URL', url)
    session = AiohttpSession(api=TelegramAPIServer.from_base(base))
    bot = Bot(token='123456:local-test', session=session)
    user = _make_user(None)
    user.language = 'fa'
    args = (user, DummyTexts(), AsyncMock(), _make_keyboard())
    try:
        assert await rich_menu.try_send_rich_main_menu(bot, 100, *args)
        callback = _make_callback()
        callback.bot = bot
        assert await rich_menu.try_edit_rich_main_menu(callback, *args)
    finally:
        await bot.session.close()
    assert [call['_method'] for call in calls] == ['sendRichMessage', 'editMessageText']
    assert calls[1]['message_id'] == '42'
    assert 'parse_mode' not in calls[1]
    for call in calls:
        payload = json.loads(call['rich_message'])
        (item,) = payload['media']
        assert item['media']['type'] == kind
        assert item['media']['media'] == url
        link = f'tg://{scheme}?id={item["id"]}'
        expected = f'<img src="{link}"/>' if kind == 'photo' else f'<video src="{link}"></video>'
        assert payload['html'].startswith(expected)
        assert payload['is_rtl'] is True
        assert payload['skip_entity_detection'] is True
        assert json.loads(call['reply_markup'])['inline_keyboard'][0][0]['callback_data'] == 'y'


@pytest.mark.parametrize(('ext', 'kind'), [('gif', 'animation'), ('Mp4', 'video')])
async def test_notice_and_startup_share_the_header(monkeypatch, ext, kind):
    url = f'https://cdn.example.org/logo.{ext}?a=1&b=2'
    monkeypatch.setattr(settings, 'MAIN_MENU_RICH_LOGO_URL', url)
    bot = AsyncMock()
    assert await rich_notify.try_send_rich_notification(bot, 123, 'Текст', with_logo=True)
    assert await rich_admin.try_send_rich_admin_message(bot, -100123, startup.render_startup_rich(_stats()))
    assert await rich_notify.try_send_rich_notification(bot, 123, 'Текст', with_logo=False)
    first, second, plain = bot.send_rich_message.await_args_list
    for call in (first, second):
        payload = call.kwargs['rich_message']
        (item,) = payload.media
        assert item.media.type == kind
        assert item.media.media == url
        assert payload.html.startswith(f'<video src="tg://video?id={item.id}"></video>')
    assert plain.kwargs['rich_message'].media is None


@pytest.mark.parametrize(
    ('ext', 'reason'),
    [
        ('mp4', 'VIDEO_INVALID'),
        ('mp4', 'file is too big'),
        ('mp4', 'file too big'),
        ('gif', 'RICH_MESSAGE_MEDIA_INVALID'),
        ('png', 'RICH_MESSAGE_PHOTO_NO_MEDIA_FOUND'),
    ],
)
@pytest.mark.parametrize('concurrent', [False, True])
async def test_media_rejected_by_telegram_keeps_notice_and_startup_text(monkeypatch, ext, reason, concurrent):
    url = f'https://cdn.example.org/head.{ext}?sig=private-query'
    monkeypatch.setattr(settings, 'MAIN_MENU_RICH_LOGO_URL', url)
    log = MagicMock()
    for module in (rich_menu, rich_admin, rich_notify, startup):
        monkeypatch.setattr(module, 'logger', log)
    bot = AsyncMock()
    failure = TelegramBadRequest(method=None, message=f'Bad Request: {reason} {url}')

    def reject_first_attempt(**kwargs):
        if bot.send_rich_message.await_count == 1:
            if concurrent:
                rich_menu._mark_logo_unavailable_once(TelegramBadRequest(method=None, message='VIDEO_INVALID'))
            raise failure

    bot.send_rich_message.side_effect = reject_first_attempt
    assert await rich_notify.try_send_rich_notification(bot, 123, 'Текст', with_logo=True)
    assert bot.send_rich_message.await_count == 2
    assert not bot.send_rich_message.await_args.kwargs['rich_message'].media
    assert rich_menu._resolve_rich_logo_url() == ''
    log.warning.assert_called_once()
    rich_menu._reset_rich_menu_availability()
    bot = AsyncMock()
    bot.send_rich_message.side_effect = failure
    service = startup.StartupNotificationService(bot)
    service.enabled = True
    service.chat_id = -100123
    service.topic_id = 7
    monkeypatch.setattr(service, '_collect_stats', AsyncMock(return_value=_stats()))
    assert await service.send_startup_notification()
    bot.send_rich_message.assert_awaited_once()
    bot.send_message.assert_awaited_once()
    assert bot.send_message.await_args.kwargs['message_thread_id'] == 7
    assert 'private-query' not in str(log.mock_calls)


async def test_media_retry_timeout_does_not_expose_signed_url_to_caller(monkeypatch):
    from traceback import format_exception

    url = 'https://cdn.example.org/head.gif?sig=private-query'
    monkeypatch.setattr(settings, 'MAIN_MENU_RICH_LOGO_URL', url)
    bot = AsyncMock()
    bot.send_rich_message.side_effect = [TelegramBadRequest(method=None, message=f'GIF_INVALID {url}'), TimeoutError()]
    with pytest.raises(TimeoutError) as timeout:
        await rich_notify.try_send_rich_notification(bot, 123, 'Текст', with_logo=True)
    assert 'private-query' not in ''.join(format_exception(timeout.value))


def test_rich_image_attachment_deduplicates_and_avoids_existing_ids():
    content = (
        '<img src="tg://photo?id=photo_0"/>'
        '<img alt="logo" src="https://logo.example/logo.png?a=1&amp;b=2"/>'
        "<IMG src='https://logo.example/logo.png?a=1&amp;b=2'/>"
    )
    message = rich_menu._input_rich_message(content, 'en')
    assert message.media and len(message.media) == 1
    media = message.media[0]
    assert media.id != 'photo_0'
    assert media.media.media == 'https://logo.example/logo.png?a=1&b=2'
    assert message.html.count(f'tg://photo?id={media.id}') == 2
    assert 'tg://photo?id=photo_0' in message.html


def test_text_only_and_escaped_image_text_stay_unchanged():
    content = '<p>&lt;img src=&quot;https://logo.example/logo.png&quot;/&gt;</p>'
    message = rich_menu._input_rich_message(content, 'fa')
    assert message.html == content
    assert not message.media
    assert message.is_rtl is True


@pytest.mark.parametrize(
    'content',
    [
        '<img' + '\t' * 30_000 + '>',
        '<img ' + 'src= ' * 30_000 + '>',
        '<img ' * 30_000,
        '<video ' * 30_000,
    ],
    ids=['whitespace', 'missing-quoted-values', 'unclosed-tags', 'unclosed-video'],
)
def test_pathological_image_markup_stays_fast(content):
    import time

    from app.utils.rich_media import prepare_rich_message

    start = time.perf_counter()
    message = prepare_rich_message(content)
    elapsed = time.perf_counter() - start

    assert elapsed < 1.0, f'image parsing took {elapsed:.3f}s'
    assert message.html == content
    assert not message.media


@pytest.mark.parametrize(
    ('content', 'expected'),
    [
        (
            '<IMG alt="a > b" SRC = \'https://logo.example/a.png\' width="2" />',
            '<IMG alt="a > b" SRC = \'tg://photo?id=photo_0\' width="2" />',
        ),
        (
            '<img alt=\' src="https://logo.example/fake.png"\' src="https://logo.example/a.png">',
            '<img alt=\' src="https://logo.example/fake.png"\' src="tg://photo?id=photo_0">',
        ),
        (
            '<img data-src="https://logo.example/fake.png" src="https://logo.example/a.png">',
            '<img data-src="https://logo.example/fake.png" src="tg://photo?id=photo_0">',
        ),
    ],
)
def test_image_sources_preserve_attribute_boundaries_and_markup(content, expected):
    from app.utils.rich_media import prepare_rich_message

    message = prepare_rich_message(content)

    assert message.html == expected
    assert message.media and len(message.media) == 1
    assert message.media[0].media.media == 'https://logo.example/a.png'


@pytest.mark.parametrize(
    'content',
    [
        '<!-- <img src="https://logo.example/a.png"> -->',
        '<span title=\'<img src="https://logo.example/a.png">\'>text</span>',
        '<img src="tg://photo?id=existing" src="https://logo.example/a.png">',
        '<img src="data:image/png;base64,AAAA">',
        '<img src="/local.png">',
        '<img src=https://logo.example/a.png>',
        '<image src="https://logo.example/a.png">',
        '<img.custom src="https://logo.example/a.png">',
        '<img src="https://logo.example/unclosed.png>',
        '<!-- <video src="https://cdn.example.org/v.mp4"></video> -->',
        '&lt;video src="https://cdn.example.org/v.mp4"&gt;',
        '<video data-src="https://cdn.example.org/v.gif"></video>',
        '<video src="tg://video?id=old" src="https://cdn.example.org/v.gif"></video>',
        '<video src="https://[broken/v.gif"></video>',
        '<span title=\'<video src="https://cdn.example.org/v.mp4"></video>\'>text</span>',
        '<img src="https://cdn.example.org:0/v.png">',
        '<img src="https://cdn.example.org/a b.png">',
    ],
)
def test_non_external_sources_and_image_text_are_preserved(content):
    from app.utils.rich_media import prepare_rich_message

    message = prepare_rich_message(content)

    assert message.html == content
    assert not message.media


@pytest.mark.parametrize(
    ('path', 'kind', 'scheme'),
    [
        ('banner.GiF?mode=1&sig=a%2Bb#v', 'animation', 'video'),
        ('banner.MP4?v=3&sig=a%2Bb', 'video', 'video'),
        ('banner.png?name=banner.mp4', 'photo', 'photo'),
        ('banner.jpg', 'photo', 'photo'),
        ('banner.webp', 'photo', 'photo'),
        ('asset?v=2#banner.gif', 'photo', 'photo'),
    ],
)
def test_rich_header_type_and_url(path, kind, scheme):
    from app.utils.rich_media import prepare_rich_message, render_rich_logo

    url = f'https://cdn.example.org/{path}'
    markup = render_rich_logo(url)
    assert markup.startswith('<video ' if scheme == 'video' else '<img ')
    if '&' in url:
        assert '&amp;' in markup
    message = prepare_rich_message(markup, is_rtl=True)
    assert message.media
    (item,) = message.media
    assert item.media.type == kind
    assert item.media.media == url
    reference = f'tg://{scheme}?id={item.id}'
    expected = f'<video src="{reference}"></video>' if scheme == 'video' else f'<img src="{reference}"/>'
    assert message.html == expected
    assert message.is_rtl is True
    assert message.skip_entity_detection is True


def test_rich_video_mixed_sources_keep_markup_and_share_only_matching_types():
    from app.utils.rich_media import prepare_rich_message

    src = 'https://cdn.example.org/v.gif?a=1&amp;b=2'
    prefix = '<audio src="tg://audio?id=video_0"></audio><img src="tg://photo?id=photo_1"/>'
    content = (
        prefix
        + f'<VIDEO title="a > b" SRC="{src}"></VIDEO>'
        + f"<video src='{src}'></video>"
        + f'<img src="{src}"/>'
        + '<video src="https://cdn.example.org/v.mp4"></video>'
    )
    message = prepare_rich_message(content)
    assert len(message.media) == 3
    animation, photo, video = message.media
    assert [entry.media.type for entry in message.media] == ['animation', 'photo', 'video']
    assert animation.media.media == photo.media.media == 'https://cdn.example.org/v.gif?a=1&b=2'
    ids = {entry.id for entry in message.media}
    assert len(ids) == 3 and ids.isdisjoint({'video_0', 'photo_1'})
    assert message.html == (
        prefix
        + f'<VIDEO title="a > b" SRC="tg://video?id={animation.id}"></VIDEO>'
        + f"<video src='tg://video?id={animation.id}'></video>"
        + f'<img src="tg://photo?id={photo.id}"/>'
        + f'<video src="tg://video?id={video.id}"></video>'
    )


def test_explicit_video_without_file_extension_stays_video():
    from app.utils.rich_media import prepare_rich_message

    url = 'http://cdn.example.org/stream?file=image.gif'
    message = prepare_rich_message(f'<video src="{url}"></video>')
    assert message.media
    (item,) = message.media
    assert item.media.type == 'video'
    assert item.media.media == url
    assert message.html == f'<video src="tg://video?id={item.id}"></video>'


@pytest.mark.parametrize(
    'url', ['ftp://cdn.example.org/v.gif', 'https://[broken/v.gif', 'https://cdn.example.org:bad/']
)
def test_invalid_rich_header_url_is_omitted(url):
    from app.utils.rich_media import render_rich_logo

    assert render_rich_logo(url) == ''
