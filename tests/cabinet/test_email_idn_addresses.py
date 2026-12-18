"""Письма на адреса с IDN-доменом (user@пример.рф).

EmailStr при регистрации хранит домен в Unicode, а smtplib кодирует MAIL FROM и
RCPT TO в ASCII: письмо падало с UnicodeEncodeError и не уходило. Проверяется
настоящий smtplib против локального SMTP-сервера: в конверт и заголовки домен
уходит в punycode (IDNA 2008), не-ASCII локальная часть — только через SMTPUTF8.
"""

from __future__ import annotations

import email.policy
import socketserver
import threading
from email.utils import parseaddr

import pytest

from app.cabinet.services.email_service import EmailService


class _SMTPHandler(socketserver.StreamRequestHandler):
    def handle(self) -> None:
        server: _SMTPServer = self.server  # type: ignore[assignment]
        self.wfile.write(b'220 test ESMTP\r\n')
        while line := self.rfile.readline():
            command = line.rstrip(b'\r\n')
            server.commands.append(command.decode('utf-8'))
            verb = command[:4].upper()
            if verb == b'EHLO':
                features = [b'250-test', b'250-8BITMIME']
                if server.smtputf8:
                    features.append(b'250-SMTPUTF8')
                features.append(b'250 HELP')
                self.wfile.write(b'\r\n'.join(features) + b'\r\n')
            elif verb == b'DATA':
                self.wfile.write(b'354 go ahead\r\n')
                data = bytearray()
                while (chunk := self.rfile.readline()) not in (b'.\r\n', b''):
                    data.extend(chunk)
                server.messages.append(bytes(data))
                self.wfile.write(b'250 queued\r\n')
            elif verb == b'QUIT':
                self.wfile.write(b'221 bye\r\n')
                return
            else:
                self.wfile.write(b'250 ok\r\n')


class _SMTPServer(socketserver.ThreadingTCPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self) -> None:
        super().__init__(('127.0.0.1', 0), _SMTPHandler)
        self.commands: list[str] = []
        self.messages: list[bytes] = []
        self.smtputf8 = False


@pytest.fixture
def smtp_server(monkeypatch):
    from app.config import settings

    server = _SMTPServer()
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setattr(settings, 'SMTP_HOST', '127.0.0.1')
    monkeypatch.setattr(settings, 'SMTP_PORT', server.server_address[1])
    monkeypatch.setattr(settings, 'SMTP_USER', None)
    monkeypatch.setattr(settings, 'SMTP_PASSWORD', None)
    monkeypatch.setattr(settings, 'SMTP_USE_TLS', False)
    monkeypatch.setattr(settings, 'SMTP_USE_SSL', False)
    monkeypatch.setattr(settings, 'SMTP_FROM_EMAIL', 'noreply@example.com')
    monkeypatch.setattr(settings, 'SMTP_FROM_NAME', 'Бот')
    monkeypatch.setattr(settings, 'SMTP_REPLY_TO', None)
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _send(to_email: str) -> bool:
    return EmailService().send_email(to_email, 'Тема', '<p>Текст</p>', queue_on_failure=False)


def _command(server: _SMTPServer, verb: str) -> str:
    """Команда с глаголом в верхнем регистре (smtplib шлёт "mail FROM:"), адрес как есть."""
    command = next(command for command in server.commands if command.upper().startswith(verb))
    head, colon, rest = command.partition(':')
    return f'{head.upper()}{colon}{rest}'


@pytest.mark.parametrize(
    'address,expected',
    [
        ('user@пример.рф', 'user@xn--e1afmkfd.xn--p1ai'),
        ('User@Пример.РФ', 'User@xn--e1afmkfd.xn--p1ai'),
        # IDNA 2008, как в email-validator: ß сохраняется, а не становится "ss".
        ('user@straße.de', 'user@xn--strae-oqa.de'),
    ],
)
def test_idn_recipient_goes_to_envelope_and_header_in_ascii(smtp_server, address, expected):
    assert _send(address) is True

    assert _command(smtp_server, 'RCPT') == f'RCPT TO:<{expected}>'
    assert 'SMTPUTF8' not in _command(smtp_server, 'MAIL')
    message = email.message_from_bytes(smtp_server.messages[0])
    assert message['To'] == expected


def test_ascii_recipient_is_unchanged(smtp_server):
    assert _send('user@example.com') is True

    assert _command(smtp_server, 'MAIL') == 'MAIL FROM:<noreply@example.com>'
    assert _command(smtp_server, 'RCPT') == 'RCPT TO:<user@example.com>'
    assert email.message_from_bytes(smtp_server.messages[0])['To'] == 'user@example.com'


def test_idn_sender_and_reply_to_are_sent_in_ascii(smtp_server, monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, 'SMTP_FROM_EMAIL', 'noreply@пример.рф')
    monkeypatch.setattr(settings, 'SMTP_REPLY_TO', 'support@пример.рф')

    assert _send('user@example.com') is True

    assert _command(smtp_server, 'MAIL') == 'MAIL FROM:<noreply@xn--e1afmkfd.xn--p1ai>'
    message = email.message_from_bytes(smtp_server.messages[0])
    assert parseaddr(message['From'])[1] == 'noreply@xn--e1afmkfd.xn--p1ai'
    assert parseaddr(message['Reply-To'])[1] == 'support@xn--e1afmkfd.xn--p1ai'
    assert message['Message-ID'].endswith('@xn--e1afmkfd.xn--p1ai>')


def test_non_ascii_local_part_uses_smtputf8_when_server_offers_it(smtp_server):
    smtp_server.smtputf8 = True

    assert _send('почта@пример.рф') is True

    assert 'SMTPUTF8' in _command(smtp_server, 'MAIL').split()
    assert _command(smtp_server, 'RCPT') == 'RCPT TO:<почта@xn--e1afmkfd.xn--p1ai>'
    message = email.message_from_bytes(smtp_server.messages[0], policy=email.policy.SMTPUTF8)
    assert message['To'] == 'почта@xn--e1afmkfd.xn--p1ai'


def test_smtputf8_message_keeps_long_unsubscribe_header_verbatim(smtp_server, monkeypatch):
    """Длинный List-Unsubscribe уходит одной строкой, без RFC 2047 encoded-words.

    Перекодированный в =?utf-8?q?...?= заголовок почтовики не разбирают, и кнопка
    «Отписаться» в один клик пропадает.
    """
    from app.config import settings

    monkeypatch.setattr(settings, 'EMAIL_UNSUBSCRIBE_MAILTO', 'unsubscribe@example.com')
    smtp_server.smtputf8 = True
    unsubscribe_url = f'https://cab.example.com/api/cabinet/public/unsubscribe?token=7.all.{"0123456789abcdef" * 4}'

    assert (
        EmailService().send_email(
            'почта@пример.рф',
            'Тема',
            '<p>Текст</p>',
            queue_on_failure=False,
            unsubscribe_url=unsubscribe_url,
        )
        is True
    )

    assert 'SMTPUTF8' in _command(smtp_server, 'MAIL').split()
    headers = smtp_server.messages[0].split(b'\r\n\r\n', 1)[0].decode('utf-8')
    expected = f'List-Unsubscribe: <{unsubscribe_url}>, <mailto:unsubscribe@example.com?subject=unsubscribe>'
    assert expected in headers.split('\r\n')
    assert 'List-Unsubscribe-Post: List-Unsubscribe=One-Click' in headers.split('\r\n')
    assert '=?' not in headers.partition('List-Unsubscribe:')[2]


def test_idn_unsubscribe_mailto_is_sent_in_ascii(smtp_server, monkeypatch):
    """mailto с доменом IDN уходит в punycode, заголовок не перекодируется в RFC 2047."""
    from app.config import settings

    monkeypatch.setattr(settings, 'EMAIL_UNSUBSCRIBE_MAILTO', 'unsubscribe@пример.рф')
    unsubscribe_url = 'https://cab.example.com/api/cabinet/public/unsubscribe?token=7.all.sig'

    assert (
        EmailService().send_email(
            'user@example.com',
            'Тема',
            '<p>Текст</p>',
            queue_on_failure=False,
            unsubscribe_url=unsubscribe_url,
        )
        is True
    )

    assert 'SMTPUTF8' not in _command(smtp_server, 'MAIL')
    headers = smtp_server.messages[0].split(b'\r\n\r\n', 1)[0].decode('ascii')
    unsubscribe_header = headers.partition('List-Unsubscribe:')[2].split('\r\n')[0]
    assert '=?' not in unsubscribe_header
    assert unsubscribe_header.strip() == (
        f'<{unsubscribe_url}>, <mailto:unsubscribe@xn--e1afmkfd.xn--p1ai?subject=unsubscribe>'
    )


def test_non_ascii_local_part_is_refused_without_smtputf8_and_without_cooldown(smtp_server):
    service = EmailService()

    assert service.send_email('почта@пример.рф', 'Тема', '<p>Текст</p>', queue_on_failure=False) is False

    assert not any(command.upper().startswith(('MAIL', 'RCPT')) for command in smtp_server.commands)
    assert service._cooldown_left() == 0


@pytest.mark.parametrize('address', ['user@пример..рф', 'user@-пример.рф'])
def test_domain_without_idna_form_is_not_sent(smtp_server, address):
    assert _send(address) is False

    assert smtp_server.commands == []
