"""Версии GitHub-действий и окружения должны совпадать во всех workflow.

Разнобой копится незаметно: новый workflow пишется с актуальными версиями,
старые остаются на прежних, и в одном репозитории оказывается пять разных
major одного действия. Дальше это перестаёт быть косметикой — сборка проходит
на одной версии и падает на другой, а разница видна только в логах.

Проверяется механически, потому что глазами такое не ловится.
"""

from __future__ import annotations

import re
from collections import defaultdict
from pathlib import Path

import pytest
import yaml


WORKFLOWS_DIR = Path(__file__).resolve().parents[2] / '.github' / 'workflows'

# uses: owner/repo@версия  (с необязательным путём внутри репозитория)
USES_RE = re.compile(r'uses:\s*(?P<action>[\w.-]+/[\w./-]+)@(?P<version>[^\s#]+)')

# Сторонние действия закрепляются на коммит: тег можно перевесить (так прошёл
# инцидент tj-actions), а задания с DOCKER_PASSWORD и packages: write исполнили
# бы подменённый код. Рядом — комментарий с версией, по нему Dependabot обновляет SHA.
SHA_PINNED = re.compile(r'^[0-9a-f]{40}$')
USES_LINE_RE = re.compile(
    r'uses:\s*(?P<action>[\w.-]+/[\w./-]+)@(?P<version>[^\s#]+)(?:\s+#\s*(?P<comment>\S+))?'
)
VERSION_COMMENT_RE = re.compile(r'^v\d+(?:\.\d+){0,2}$')

PYTHON_VERSION_RE = re.compile(r'python-version:\s*(?P<quote>["\']?)(?P<version>[^"\'\s]+)(?P=quote)')

# Версия PostgreSQL из docker-compose обязана быть среди версий CI: именно
# на ней проверяются блокировки строк и ограничения схемы.
MATRIX_POSTGRES = '${{ matrix.postgres }}'


def _workflow_files() -> list[Path]:
    files = sorted(WORKFLOWS_DIR.glob('*.yml')) + sorted(WORKFLOWS_DIR.glob('*.yaml'))
    assert files, 'не найдено ни одного workflow'
    return files


def _collect(pattern: re.Pattern, group: str) -> dict[str, set[str]]:
    """Собирает `значение -> {файлы, где встретилось}`."""
    found: dict[str, set[str]] = defaultdict(set)
    for path in _workflow_files():
        for match in pattern.finditer(path.read_text(encoding='utf-8')):
            found[match.group(group)].add(path.name)
    return found


def test_every_action_is_pinned_to_a_single_version() -> None:
    """Одно действие — одна версия во всём репозитории."""
    versions: dict[str, dict[str, set[str]]] = defaultdict(lambda: defaultdict(set))

    for path in _workflow_files():
        for match in USES_RE.finditer(path.read_text(encoding='utf-8')):
            versions[match.group('action')][match.group('version')].add(path.name)

    conflicts = {
        action: {version: sorted(files) for version, files in by_version.items()}
        for action, by_version in versions.items()
        if len(by_version) > 1
    }

    assert not conflicts, f'одно действие закреплено на разные версии: {conflicts}'


def test_all_actions_are_pinned() -> None:
    """Плавающих ссылок вроде @main или @master быть не должно."""
    floating: dict[str, set[str]] = defaultdict(set)

    for path in _workflow_files():
        for match in USES_RE.finditer(path.read_text(encoding='utf-8')):
            version = match.group('version')
            if version in {'main', 'master', 'latest', 'HEAD'}:
                floating[f'{match.group("action")}@{version}'].add(path.name)

    assert not floating, f'действие без закреплённой версии: {dict(floating)}'


def test_actions_are_pinned_to_commit_sha_with_version_comment() -> None:
    """Каждое действие — полный SHA коммита и комментарий вида ``# v7.0.1``."""
    problems: dict[str, set[str]] = defaultdict(set)

    for path in _workflow_files():
        for match in USES_LINE_RE.finditer(path.read_text(encoding='utf-8')):
            ref = f'{match.group("action")}@{match.group("version")}'
            if not SHA_PINNED.match(match.group('version')):
                problems[f'{ref} (не SHA)'].add(path.name)
            elif not VERSION_COMMENT_RE.match(match.group('comment') or ''):
                problems[f'{ref} (нет комментария с версией)'].add(path.name)

    assert not problems, f'действия без закрепления на коммит: { {k: sorted(v) for k, v in problems.items()} }'


def test_same_sha_carries_the_same_version_comment() -> None:
    """Комментарий — единственное, что читает человек; он не должен врать."""
    comments: dict[str, set[str]] = defaultdict(set)

    for path in _workflow_files():
        for match in USES_LINE_RE.finditer(path.read_text(encoding='utf-8')):
            comments[f'{match.group("action")}@{match.group("version")}'].add(match.group('comment') or '')

    mismatched = {ref: sorted(found) for ref, found in comments.items() if len(found) > 1}
    assert not mismatched, f'один SHA подписан разными версиями: {mismatched}'


def test_every_workflow_limits_the_token() -> None:
    """Без блока permissions GITHUB_TOKEN получает права по умолчанию репозитория."""
    missing = []
    for path in _workflow_files():
        workflow = yaml.safe_load(path.read_text(encoding='utf-8'))
        jobs = (workflow.get('jobs') or {}).values()
        if 'permissions' in workflow:
            continue
        if jobs and all('permissions' in job for job in jobs):
            continue
        missing.append(path.name)

    assert not missing, f'workflow без permissions: {missing}'


def test_python_version_is_the_same_everywhere() -> None:
    """Тесты, линтер и аудит обязаны идти на одной версии Python."""
    versions = _collect(PYTHON_VERSION_RE, 'version')
    assert len(versions) == 1, f'в CI разные версии Python: { {v: sorted(f) for v, f in versions.items()} }'


def test_python_version_matches_pyproject() -> None:
    """CI не должен проверять код на версии, которую проект не поддерживает."""
    versions = _collect(PYTHON_VERSION_RE, 'version')
    ci_version = next(iter(versions))

    pyproject = (WORKFLOWS_DIR.parents[1] / 'pyproject.toml').read_text(encoding='utf-8')
    requires = re.search(r"requires-python\s*=\s*['\"]([^'\"]+)['\"]", pyproject)
    assert requires, 'в pyproject не задан requires-python'

    assert ci_version in requires.group(1), f'CI гоняет Python {ci_version}, а pyproject требует {requires.group(1)}'


def _ci_postgres_images() -> dict[str, set[str]]:
    """Образы сервиса postgres во всех workflow; ``${{ matrix.postgres }}`` раскрывается по матрице."""
    found: dict[str, set[str]] = defaultdict(set)
    for path in _workflow_files():
        workflow = yaml.safe_load(path.read_text(encoding='utf-8'))
        for job in (workflow.get('jobs') or {}).values():
            image = ((job.get('services') or {}).get('postgres') or {}).get('image')
            if not image:
                continue
            if MATRIX_POSTGRES in image:
                matrix = job['strategy']['matrix']
                versions = {str(version) for version in matrix.get('postgres', [])}
                versions.update(str(entry['postgres']) for entry in matrix.get('include', []) if 'postgres' in entry)
                assert versions, f'{path.name}: в матрице не заданы версии PostgreSQL'
                images = {image.replace(MATRIX_POSTGRES, version) for version in versions}
            else:
                images = {image}
            for resolved in images:
                assert '${{' not in resolved, f'{path.name}: не раскрыт шаблон в образе {resolved}'
                found[resolved].add(path.name)
    return found


def test_postgres_image_matches_production_compose() -> None:
    """Тестовая база должна быть той же версии, что и боевая.

    Смысл тестов на PostgreSQL — проверить поведение конкретного движка.
    Разъехавшиеся версии превращают их в проверку чего-то другого. CI может
    дополнительно гонять и другие версии (матрица), но боевая среди них обязана быть.
    """
    ci_images = _ci_postgres_images()
    if not ci_images:
        pytest.skip('в CI нет сервиса PostgreSQL')

    compose = (WORKFLOWS_DIR.parents[1] / 'docker-compose.yml').read_text(encoding='utf-8')
    compose_images = set(re.findall(r'image:\s*(postgres:[\w.-]+)', compose))
    assert compose_images, 'в docker-compose.yml нет образа postgres'

    assert compose_images <= set(ci_images), f'в CI {sorted(ci_images)}, в docker-compose {sorted(compose_images)}'
