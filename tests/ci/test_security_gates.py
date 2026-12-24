"""Аудит зависимостей и сканирование образа блокируют, а не только сообщают.

Неблокирующий отчёт никто не читает: известная уязвимость в зависимости или
системном пакете образа проходила в main и в опубликованный образ. Исключения
допускаются только списком в репозитории — с причиной у каждой записи, чтобы
неисправимая находка (нет версии с исправлением) не держала CI красным.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml


REPO_ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = REPO_ROOT / '.github' / 'workflows'
PIP_AUDIT_ALLOWLIST = REPO_ROOT / '.github' / 'pip-audit-allowlist.txt'
TRIVY_IGNORE = REPO_ROOT / '.github' / 'trivyignore'
ADVISORY_ID = re.compile(r'^(?:GHSA-[\w-]+|CVE-\d{4}-\d+|PYSEC-\d{4}-\d+)$')


def _steps(workflow: str, job: str) -> list[dict]:
    data = yaml.safe_load((WORKFLOWS / workflow).read_text(encoding='utf-8'))
    return data['jobs'][job]['steps']


def _step_using(steps: list[dict], action: str) -> list[tuple[int, dict]]:
    return [(index, step) for index, step in enumerate(steps) if str(step.get('uses', '')).startswith(action)]


def test_pip_audit_blocks_and_reads_the_allowlist() -> None:
    steps = _steps('security-audit.yml', 'pip-audit')
    (audit,) = [step for step in steps if 'pip-audit' in str(step.get('run', ''))]

    assert not audit.get('continue-on-error'), 'pip-audit не должен быть необязательным'
    assert '.github/pip-audit-allowlist.txt' in audit['run']
    assert '--ignore-vuln' in audit['run']


def _allowlist_entries(path: Path) -> list[str]:
    entries = []
    for raw in path.read_text(encoding='utf-8').splitlines():
        line = raw.strip()
        if not line or line.startswith('#'):
            continue
        entries.append(line)
    return entries


@pytest.mark.parametrize('path', [PIP_AUDIT_ALLOWLIST, TRIVY_IGNORE])
def test_allowlist_entries_are_ids_with_a_reason(path: Path) -> None:
    """Каждая запись — идентификатор и причина в комментарии на той же строке."""
    assert path.exists(), f'нет файла {path.name}'
    for entry in _allowlist_entries(path):
        identifier, _, reason = entry.partition('#')
        assert ADVISORY_ID.match(identifier.strip()), f'{path.name}: не идентификатор уязвимости: {entry}'
        assert reason.strip(), f'{path.name}: у исключения нет причины: {entry}'


@pytest.mark.parametrize(('workflow', 'job', 'push_step'), [('docker-registry.yml', 'build-and-push', 'build')])
def test_trivy_gate_runs_before_the_image_is_pushed(workflow: str, job: str, push_step: str) -> None:
    steps = _steps(workflow, job)
    gates = [
        (index, step)
        for index, step in _step_using(steps, 'aquasecurity/trivy-action@')
        if str(step['with'].get('exit-code')) == '1'
    ]
    assert gates, 'нет блокирующего шага Trivy'
    gate_index, gate = gates[0]

    assert gate['with']['severity'] == 'HIGH,CRITICAL'
    assert gate['with']['ignore-unfixed'] is True
    assert gate['with']['trivyignores'] == '.github/trivyignore'
    assert 'if' not in gate, 'сканирование должно идти и на pull request'

    push_index = next(index for index, step in enumerate(steps) if step.get('id') == push_step)
    assert gate_index < push_index, 'образ публикуется до проверки Trivy'


def test_docker_hub_publishes_only_after_the_same_gate() -> None:
    steps = _steps('docker-hub.yml', 'build')
    gates = [
        index
        for index, step in _step_using(steps, 'aquasecurity/trivy-action@')
        if str(step['with'].get('exit-code')) == '1'
    ]
    push_index = next(index for index, step in enumerate(steps) if step.get('name') == 'Build and push Docker image')

    assert gates and gates[0] < push_index, 'Docker Hub получает образ без проверки Trivy'
