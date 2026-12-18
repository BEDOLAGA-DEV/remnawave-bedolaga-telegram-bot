"""User-controlled values in email broadcasts are escaped (INJ-6).

{{user_name}} comes from the Telegram name or the cabinet registration form,
{{email}} from the user. Inserted raw, a name like ``<a href=...>`` became a
live link in a genuine email from the operator's domain.
"""

import pytest

from app.cabinet.services.email_layout import reset_email_layout_cache
from app.services.broadcast_service import EmailBroadcastService, _EmailRecipient


EVIL_NAME = '<a href="https://evil.example/login">Подтвердите аккаунт</a>'


@pytest.fixture(autouse=True)
def _clean_layout_cache():
    reset_email_layout_cache()
    yield
    reset_email_layout_cache()


def _recipient(**overrides) -> _EmailRecipient:
    base = dict(email='vasya@example.com', user_name='Вася', user_id=7, language='ru')
    base.update(overrides)
    return _EmailRecipient(**base)


@pytest.mark.parametrize('document', [False, True], ids=['fragment', 'full-document'])
def test_user_name_and_email_are_escaped_in_body(document):
    fragment = '<p>Привет, {{user_name}} ({{email}})</p>'
    template = f'<!DOCTYPE html><html><body>{fragment}</body></html>' if document else fragment
    _subject, body = EmailBroadcastService.render_email(
        'Hi', template, _recipient(user_name=EVIL_NAME, email='"><script>x</script>@example.com')
    )

    assert '<a href="https://evil.example/login">' not in body
    assert '&lt;a href=&quot;https://evil.example/login&quot;&gt;' in body
    assert '<script>' not in body


def test_subject_strips_line_breaks_and_keeps_text():
    subject, _body = EmailBroadcastService.render_email(
        'Привет, {{user_name}}\r\nBcc: victim@example.com',
        '<p>x</p>',
        _recipient(user_name='Вася\nX-Injected: 1'),
    )

    assert '\r' not in subject and '\n' not in subject
    assert subject == 'Привет, Вася X-Injected: 1 Bcc: victim@example.com'


def test_plain_values_render_unchanged():
    subject, body = EmailBroadcastService.render_email(
        'Привет, {{user_name}}', '<p>{{user_name}} ({{email}})</p>', _recipient(), 'https://x/unsub?u=7'
    )
    assert subject == 'Привет, Вася'
    assert '<p>Вася (vasya@example.com)</p>' in body
