from types import SimpleNamespace

import pytest

from ai_support_bot.app.services.app_updates import app_update_answer
from ai_support_bot.app.services.support_policy import SUPPORT_POLICY


def user(text):
    return SimpleNamespace(role='user', content=text)


def test_real_request_with_confusable_apk():
    assert 'Google Play' in app_update_answer('Да, давай арк', [user('обновить Incy на Android')])
    assert 'обновить' in app_update_answer('Как обновить до 4.07')


def test_951_incy_apk_never_switches_to_happ():
    answer = app_update_answer('А можно APK?', [user('Как обновить Incy на андроиде?'),
        SimpleNamespace(role='assistant', content='Скачайте Happ https://example.org/Happ.apk')])
    assert 'https://play.google.com/store/apps/details?id=llc.itdev.incy' in answer
    assert 'APK' in answer and 'Google Play' in answer
    assert 'happ' not in answer.lower() and 'example.org' not in answer


@pytest.mark.parametrize('question, expected', [
    ('Incy APK', 'llc.itdev.incy'), ('Хапп апк', 'Happ.apk'),
    ('Как обновить Инси на Android TV?', 'llc.itdev.incy'),
    ('Новая версия Incy для Windows', 'incy-windows-setup.exe'),
    ('Как обновить Happ на виндовс?', 'setup-Happ.x64.exe'),
    ('Обновить Incy на айфоне', 'id6756943388'), ('Обновить Happ на iOS', 'id6504287215'),
    ('Обновить Incy на макбуке', 'incy-macos-intel.dmg'), ('Скачать Happ для Mac', 'Happ.macOS.universal.dmg'),
])
def test_catalog(question, expected):
    answer = app_update_answer(question)
    assert expected in answer
    for word in answer.split():
        if word.startswith('https://'):
            assert word in SUPPORT_POLICY


@pytest.mark.parametrize('question', [
    'Как обновить подписку в Incy?', 'Не обновляется список серверов в Happ',
    'Обновить ключ', 'Как продлить подписку в Incy?', 'Оплатил, дата не обновилась',
    'Обновить подписку на месяц', 'Ошибка обновления подписки', 'Не работает VPN',
    'После обновления Incy перестал работать интернет', 'Обновил приложение, не помогло',
    'Как обновить Windows?', 'Как обновить Shadowrocket?', 'Как обновить ссылку в приложении?',
])
def test_other_routes_keep_control(question):
    assert app_update_answer(question, [user('У меня Incy на Android')]) is None


def test_followup_and_correction():
    assert 'llc.itdev.incy' in app_update_answer('А как обновить приложение?', [user('Инси на Android')])
    assert 'Happ.apk' in app_update_answer('Happ APK', [user('У меня Incy')])
    assert 'llc.itdev.incy' in app_update_answer('Incy', [user('Дайте APK')])
    assert 'llc.itdev.incy' in app_update_answer('Android', [user('Как обновить Incy?')])


@pytest.mark.parametrize('question', ['APK', 'Как обновить приложение?', 'Как обновить Incy?',
                                      'Как обновить Happ или Incy на Android?', 'Как обновить?'])
def test_clarify_instead_of_guessing(question):
    answer = app_update_answer(question)
    assert '?' in answer and 'https://' not in answer


def test_link_followup_is_scoped_to_download():
    assert 'llc.itdev.incy' in app_update_answer('Дайте ссылку', [user('Как обновить Incy на Android?')])
    assert app_update_answer('Дайте ссылку', [user('У меня Incy')]) is None
    assert app_update_answer('Incy не работает', [user('Как обновить Incy на Android?')]) is None
    assert app_update_answer('Как обновить?', [user('Как продлить подписку?')]) is None


