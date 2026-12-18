"""Rock-solid guards for localization integrity.

These catch the failure modes that caused real bugs:
  * keys present in ru but missing from another language  -> silent ru fallback
  * a {placeholder} that differs between languages         -> .format() KeyError /
                                                              missing data at runtime
  * texts.t('KEY') with no fallback for a key absent in ru -> runtime KeyError

If any of these fail, a localization change drifted — fix the locale, not the test.
"""

import ast
import json
import re
from pathlib import Path

import pytest


LOCALE_DIR = Path(__file__).resolve().parents[1] / 'app' / 'localization' / 'locales'
APP_DIR = Path(__file__).resolve().parents[1] / 'app'
LANGS = ['ru', 'en', 'ua', 'fa', 'zh']
PLACEHOLDER_RE = re.compile(r'\{[^}]*\}')
# Keys resolved dynamically in Texts._get_value (not stored in the JSON files).
DYNAMIC_KEYS = {'RULES_TEXT'}


@pytest.fixture(scope='module')
def locales():
    return {lang: json.loads((LOCALE_DIR / f'{lang}.json').read_text(encoding='utf-8')) for lang in LANGS}


def test_all_locales_have_identical_keys(locales):
    ru_keys = set(locales['ru'])
    for lang in LANGS:
        if lang == 'ru':
            continue
        keys = set(locales[lang])
        missing = sorted(ru_keys - keys)
        extra = sorted(keys - ru_keys)
        assert not missing, f'{lang}.json is missing {len(missing)} keys present in ru: {missing[:15]}'
        assert not extra, f'{lang}.json has {len(extra)} keys not in ru: {extra[:15]}'


def test_placeholders_consistent_across_locales(locales):
    """Every {placeholder} must be identical across languages — the code calls
    .format() on the result, so a drifted placeholder breaks at runtime."""
    ru = locales['ru']
    problems = []
    for key, ru_val in ru.items():
        if not isinstance(ru_val, str):
            continue
        ru_ph = sorted(PLACEHOLDER_RE.findall(ru_val))
        for lang in LANGS:
            if lang == 'ru':
                continue
            val = locales[lang].get(key)
            if not isinstance(val, str):
                continue
            ph = sorted(PLACEHOLDER_RE.findall(val))
            if ph != ru_ph:
                problems.append(f'{key} [{lang}]: ru={ru_ph} vs {lang}={ph}')
    assert not problems, 'Placeholder mismatches (would break .format()):\n' + '\n'.join(problems[:25])


def _iter_t_calls():
    for path in APP_DIR.rglob('*.py'):
        try:
            tree = ast.parse(path.read_text(encoding='utf-8'))
        except SyntaxError:
            continue
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == 't'
                and node.args
                and isinstance(node.args[0], ast.Constant)
                and isinstance(node.args[0].value, str)
            ):
                yield path, node


def test_t_calls_without_default_exist_in_ru(locales):
    """texts.t('KEY') with NO fallback raises KeyError if the key is absent from ru.
    Every such referenced key must exist in ru.json."""
    ru = locales['ru']
    offenders = set()
    for path, node in _iter_t_calls():
        if len(node.args) != 1:
            continue
        key = node.args[0].value
        if key not in DYNAMIC_KEYS and key not in ru:
            offenders.add(f'{key}  ({path.relative_to(APP_DIR.parent)})')
    assert not offenders, 'texts.t(key) with no fallback for a key missing from ru.json:\n' + '\n'.join(
        sorted(offenders)[:25]
    )


def test_t_calls_with_static_default_exist_in_ru(locales):
    """texts.t('KEY', 'статический дефолт') с ключом вне ru.json отдаёт русский
    дефолт ВСЕМ языкам — ключ обязан быть в локалях. Динамические дефолты
    (f-строки с настраиваемыми названиями платёжек и т.п.) — осознанный паттерн
    «locale override поверх настройки», их не проверяем."""
    ru = locales['ru']
    offenders = set()
    for path, node in _iter_t_calls():
        if len(node.args) < 2 or not isinstance(node.args[1], ast.Constant):
            continue
        if not isinstance(node.args[1].value, str):
            continue
        key = node.args[0].value
        if key not in DYNAMIC_KEYS and key not in ru:
            offenders.add(f'{key}  ({path.relative_to(APP_DIR.parent)})')
    assert not offenders, (
        'texts.t(key, static_default) для ключа, отсутствующего в ru.json '
        '(все языки получают дефолт) — добавьте ключ во все локали:\n' + '\n'.join(sorted(offenders)[:25])
    )


def test_lookups_of_locale_keys_carry_no_fallback(locales):
    """Запасной текст при ключе из локалей не показывается никогда: ключ найдётся в
    языке пользователя, в языке по умолчанию или во встроенной русской локали. Такой
    текст только расходится с локалью и вводит читателя кода в заблуждение. Запасной
    текст оставлен там, где ключа в локалях нет намеренно: строка из настроек, которую
    оператор может переопределить своим ключом."""
    from app.localization.locale_keys import normalize_key

    ru = {normalize_key(key) for key in locales['ru']}
    offenders = set()
    for path in APP_DIR.rglob('*.py'):
        tree = ast.parse(path.read_text(encoding='utf-8'))
        for node in ast.walk(tree):
            if not (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.args
                and isinstance(node.args[0], ast.Constant)
                and isinstance(node.args[0].value, str)
            ):
                continue
            is_lookup = node.func.attr == 't' or (
                node.func.attr == 'get' and isinstance(node.func.value, ast.Name) and node.func.value.id == 'texts'
            )
            has_fallback = len(node.args) > 1 or any(keyword.arg == 'default' for keyword in node.keywords)
            if is_lookup and has_fallback and normalize_key(node.args[0].value) in ru:
                offenders.add(f'{node.args[0].value}  ({path.relative_to(APP_DIR.parent)}:{node.lineno})')
    assert not offenders, (
        'Запасной текст для ключа из локалей не показывается никогда — уберите его, '
        'текст живёт в locales/*.json:\n' + '\n'.join(sorted(offenders)[:25])
    )


@pytest.mark.parametrize(
    'key',
    [
        'registration_invite_required',
        'registration_check_unavailable',
        'registration_contact_support',
    ],
)
def test_invite_only_keys_exist_in_every_locale(locales, key):
    assert all(key in locales[lang] for lang in LANGS)


@pytest.mark.parametrize('lang', LANGS)
def test_every_locale_key_resolves_as_written(locales, lang):
    """Загрузчик нормализует ключи (верхний регистр), а код ищет ключ так, как он
    записан в локали. Ключ с другим регистром не должен теряться: без запасного
    текста это KeyError, с запасным — чужой язык."""
    from app.localization.texts import get_texts

    texts = get_texts(lang)
    absent = object()
    missing = sorted(key for key in locales[lang] if texts.get(key, absent) is absent)
    assert not missing, f'{lang}: keys not resolvable as written: {missing[:15]}'


def test_admin_keyboard_wrapper_keys_exist_in_all_locales(locales):
    """The _t(texts, key, fallback) wrapper must not bypass the locale guard."""
    path = APP_DIR / 'keyboards' / 'admin.py'
    tree = ast.parse(path.read_text(encoding='utf-8'))
    keys = {
        node.args[1].value
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == '_t'
        and len(node.args) > 1
        and isinstance(node.args[1], ast.Constant)
        and isinstance(node.args[1].value, str)
    }
    from app.keyboards.admin import BROADCAST_BUTTONS

    keys.update(config['text_key'] for config in BROADCAST_BUTTONS.values())
    for language in LANGS:
        assert not (keys - locales[language].keys()), (language, sorted(keys - locales[language].keys()))
