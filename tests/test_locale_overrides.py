"""Operator locale overrides apply only the operator's own texts.

Until this change the bot copied its built-in locales into LOCALES_PATH on the
first start and never updated them: the copy shadowed every later text fix.
"""

import json

import pytest

from app.localization import loader, texts


# Текст ru.json из выпуска 28.03.2026 — такой лежал в копиях, сделанных ботом.
OLD_SHIPPED_PROMPT = 'Опишите проблему (до 500 символов) или отправьте фото c подписью:'


@pytest.fixture
def operator_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(loader.settings, 'LOCALES_PATH', str(tmp_path))
    loader.clear_locale_cache()
    yield tmp_path
    loader.clear_locale_cache()


def _builtin(language: str, key: str) -> str:
    return json.loads((loader._DEFAULT_LOCALES_DIR / f'{language}.json').read_text(encoding='utf-8'))[key]


def test_start_does_not_copy_builtin_locales(operator_dir, monkeypatch):
    target = operator_dir / 'locales'
    monkeypatch.setattr(loader.settings, 'LOCALES_PATH', str(target))

    loader.ensure_locale_templates()

    assert target.is_dir()
    assert list(target.iterdir()) == []


def test_old_copy_made_by_the_bot_is_ignored(operator_dir):
    from app.localization.locale_keys import locale_text_fingerprint

    assert (
        locale_text_fingerprint('ru', 'TICKET_MESSAGE_INPUT', OLD_SHIPPED_PROMPT) in loader._shipped_text_fingerprints()
    )
    (operator_dir / 'ru.json').write_text(
        json.dumps({'TICKET_MESSAGE_INPUT': OLD_SHIPPED_PROMPT}, ensure_ascii=False), encoding='utf-8'
    )

    assert loader.load_locale('ru')['TICKET_MESSAGE_INPUT'] == _builtin('ru', 'TICKET_MESSAGE_INPUT')


def test_operator_text_still_wins_next_to_an_old_copy(operator_dir):
    (operator_dir / 'ru.json').write_text(
        json.dumps(
            {'TICKET_MESSAGE_INPUT': OLD_SHIPPED_PROMPT, 'TICKET_TITLE_INPUT': 'Synthetic operator title prompt:'},
            ensure_ascii=False,
        ),
        encoding='utf-8',
    )

    merged = loader.load_locale('ru')

    assert merged['TICKET_MESSAGE_INPUT'] == _builtin('ru', 'TICKET_MESSAGE_INPUT')
    assert merged['TICKET_TITLE_INPUT'] == 'Synthetic operator title prompt:'


def test_incomplete_default_language_falls_back_to_builtin_russian(operator_dir, monkeypatch):
    # Оператор добавил свой язык, перевёл один ключ и сделал язык основным.
    (operator_dir / 'xx.json').write_text(json.dumps({'TICKET_TITLE_INPUT': 'Synthetic xx title:'}), encoding='utf-8')
    monkeypatch.setattr(texts, 'DEFAULT_LANGUAGE', 'xx')

    xx = texts.Texts('xx')

    assert xx.t('TICKET_TITLE_INPUT') == 'Synthetic xx title:'
    assert xx.t('TICKET_MESSAGE_INPUT') == _builtin('ru', 'TICKET_MESSAGE_INPUT')


@pytest.mark.parametrize('language', ['ru', 'en'])
def test_lowercase_key_finds_its_translation(operator_dir, language):
    assert texts.Texts(language).t('registration_invite_required') == _builtin(language, 'registration_invite_required')


def test_fingerprint_accepts_non_json_yaml_values():
    import datetime

    from app.localization.locale_keys import locale_text_fingerprint

    assert len(locale_text_fingerprint('ru', 'SYNTHETIC_DATE', datetime.date(2026, 1, 1))) == 16


def test_yaml_override_with_unquoted_date_keeps_texts_working(operator_dir):
    pytest.importorskip('yaml')
    (operator_dir / 'ru.yml').write_text(
        'SYNTHETIC_RELEASE_DATE: 2026-01-01\nTICKET_TITLE_INPUT: "Synthetic operator title prompt:"\n', encoding='utf-8'
    )

    ru = texts.Texts('ru')

    assert ru.t('TICKET_TITLE_INPUT') == 'Synthetic operator title prompt:'
    assert texts.Texts('en').t('TICKET_TITLE_INPUT') == _builtin('en', 'TICKET_TITLE_INPUT')


def test_loader_keeps_private_key_normalizer_for_existing_importers():
    """Нормализатор переехал в locale_keys; старое имя в loader остаётся для тех, кто его импортирует."""
    from app.localization.loader import _normalize_key
    from app.localization.locale_keys import normalize_key

    assert _normalize_key is normalize_key
    assert _normalize_key(' registration contact_support ') == 'REGISTRATION_CONTACT_SUPPORT'
