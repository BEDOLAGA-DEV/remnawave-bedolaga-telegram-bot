"""Собирает app/localization/shipped_text_fingerprints.txt из истории git.

С коммита 31c56009 бот при первом запуске копировал встроенные локали целиком в
каталог оператора (LOCALES_PATH) и больше их не обновлял. Такая копия перекрывала
каждое следующее исправление текстов. Загрузчик не применяет из файла оператора
текст, дословно совпадающий с одним из когда-либо выпущенных: это копия, а не
правка оператора. Здесь собираются отпечатки всех таких текстов — по каждой
версии файлов локалей с 31c56009 до текущего коммита.

Список заморожен: копий бот больше не делает. Пересобирать нужно, только если до
выхода исправления в ветке менялись файлы локалей:
    uv run python -m scripts.generate_shipped_locale_fingerprints
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

from app.localization.locale_keys import locale_text_fingerprint, normalize_locale_dict


ROOT = Path(__file__).resolve().parents[1]
OUTPUT = ROOT / 'app' / 'localization' / 'shipped_text_fingerprints.txt'
LOCALES = 'app/localization/locales'
# Коммит, с которого бот копировал локали в LOCALES_PATH (ensure_locale_templates).
SEEDING_SINCE = '31c560093dd20f8636207b160e2b0e6346a3647e'


def _git(*args: str) -> bytes:
    git = shutil.which('git')
    if git is None:
        raise RuntimeError('git не найден в PATH — историю локалей взять неоткуда')
    # Аргументы задаёт сам скрипт, путь к git взят из PATH через which — внешнего ввода нет.
    return subprocess.run([git, *args], cwd=ROOT, capture_output=True, check=True).stdout  # noqa: S603


def collect() -> set[str]:
    commits = [SEEDING_SINCE, *_git('rev-list', f'{SEEDING_SINCE}..HEAD', '--', LOCALES).decode().split()]
    seen_blobs: set[str] = set()
    fingerprints: set[str] = set()
    for commit in commits:
        for line in _git('ls-tree', commit, f'{LOCALES}/').decode().splitlines():
            meta, path = line.split('\t', 1)
            blob = meta.split()[2]
            if not path.endswith('.json') or blob in seen_blobs:
                continue
            seen_blobs.add(blob)
            try:
                data = json.loads(_git('cat-file', 'blob', blob).decode('utf-8'))
            except (UnicodeDecodeError, json.JSONDecodeError):
                continue
            language = Path(path).stem
            for key, value in normalize_locale_dict(data).items():
                fingerprints.add(locale_text_fingerprint(language, key, value))
    return fingerprints


def main() -> int:
    fingerprints = collect()
    OUTPUT.write_text(''.join(f'{item}\n' for item in sorted(fingerprints)), encoding='utf-8', newline='\n')
    print(f'{OUTPUT.relative_to(ROOT)}: {len(fingerprints)}')
    return 0


if __name__ == '__main__':
    sys.exit(main())
