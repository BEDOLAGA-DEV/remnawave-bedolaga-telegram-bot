"""Базовые образы Dockerfile закреплены по digest.

Тег вроде ``python:3.14-slim`` перезаписывается при каждой пересборке upstream:
скомпрометированный или просто сломанный образ под тем же тегом попал бы в
публикуемый образ бота без единого изменения в репозитории. Digest неизменяем,
а свежие digest'ы приносит Dependabot (экосистема docker в dependabot.yml).
"""

from __future__ import annotations

import re
from pathlib import Path

import yaml


REPO_ROOT = Path(__file__).resolve().parents[2]
DOCKERFILE = REPO_ROOT / 'Dockerfile'
IMAGE_REF = re.compile(r'^(?:FROM\s+(?:--platform=\S+\s+)?|COPY\s+--from=)(?P<image>\S+)', re.MULTILINE)
DIGEST = re.compile(r'@sha256:[0-9a-f]{64}$')


def _external_images() -> list[str]:
    text = DOCKERFILE.read_text(encoding='utf-8')
    stages = set(re.findall(r'^FROM\s+\S+\s+AS\s+(\S+)', text, re.MULTILINE | re.IGNORECASE))
    images = [match.group('image') for match in IMAGE_REF.finditer(text)]
    return [image for image in images if image not in stages]


def test_every_base_image_is_pinned_by_digest() -> None:
    images = _external_images()

    assert images, 'в Dockerfile не найдено ни одного образа'
    unpinned = [image for image in images if not DIGEST.search(image)]
    assert not unpinned, f'образы без digest: {unpinned}'


def test_pinned_images_keep_a_readable_tag() -> None:
    """Тег перед digest нужен Dependabot и человеку: по нему видно, что обновлять."""
    for image in _external_images():
        name_and_tag = image.split('@', 1)[0]
        assert ':' in name_and_tag.rsplit('/', 1)[-1], f'у образа нет тега: {image}'


def test_dependabot_watches_the_dockerfile() -> None:
    config = yaml.safe_load((REPO_ROOT / '.github' / 'dependabot.yml').read_text(encoding='utf-8'))
    ecosystems = {(entry['package-ecosystem'], entry['directory']) for entry in config['updates']}

    assert ('docker', '/') in ecosystems
