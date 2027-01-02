import re
from asyncio import Lock, sleep
from contextlib import ExitStack, suppress
from datetime import UTC, datetime, timedelta
from pathlib import Path

import boto3.session
from botocore.client import BaseClient
from botocore.config import Config

from app.services.backup_s3_config import DeliveryResult, S3Target
from app.utils.backup_io import run_file_operation


_ARCHIVE = re.compile(r'backup_[0-9]{8}_[0-9]{6}(?:\.tar)?\.zip')
_upload_lock = Lock()
type Candidate = tuple[datetime, str]


def _client(target: S3Target, cleanup: ExitStack) -> BaseClient:
    client = boto3.session.Session().client(
        's3',
        aws_access_key_id=target.access_key.get_secret_value(),
        aws_secret_access_key=target.secret_key.get_secret_value(),
        region_name=target.region,
        endpoint_url=target.endpoint,
        config=Config(
            connect_timeout=10,
            read_timeout=120,
            retries={'total_max_attempts': 1},
            # Пустой endpoint означает AWS даже при наличии AWS_ENDPOINT_URL в окружении.
            ignore_configured_endpoint_urls=True,
            request_checksum_calculation='when_required',
            response_checksum_validation='when_required',
        ),
    )
    # При отмене вызывающая задача дождётся потока, но уже не получит его результат.
    cleanup.callback(client.close)
    return client


def _prefix(target: S3Target) -> str:
    return f'{target.prefix}/' if target.prefix else ''


def _snapshot(client: BaseClient, target: S3Target) -> tuple[int, list[Candidate]]:
    prefix = _prefix(target)
    total = 0
    candidates: list[Candidate] = []
    complete = False
    paginator = client.get_paginator('list_objects_v2')
    for page in paginator.paginate(Bucket=target.bucket, Prefix=prefix):
        complete = page.get('IsTruncated') is False
        for item in page.get('Contents', []):
            key = item['Key']
            if not key.startswith(prefix):
                continue
            total += item['Size']
            if _ARCHIVE.fullmatch(key[len(prefix) :]):
                candidates.append((item['LastModified'].astimezone(UTC), key))
    if not complete:
        raise ValueError('Неполный список объектов S3')
    return total, candidates


def _old_keys(target: S3Target, objects: list[Candidate], current: str, keep: int) -> list[str]:
    if not keep:
        return []
    if target.retain_unit == 'count':
        ordered = sorted(objects, key=lambda row: (row[0], row[1] == current, row[1]), reverse=True)
        return [key for _, key in ordered[keep:] if key != current]
    now = datetime.now(UTC)
    if keep >= now.toordinal():
        # Срок охватывает все представимые даты. Вычитание вышло бы за диапазон datetime.
        return []
    cutoff = now - timedelta(days=keep)
    return [key for modified, key in objects if modified < cutoff and key != current]


async def _remove(client: BaseClient, target: S3Target, keys: list[str], warnings: list[str]) -> None:
    failures = 0
    for key in keys:
        try:
            await run_file_operation(client.delete_object, Bucket=target.bucket, Key=key)
        except Exception:
            failures += 1
    if failures:
        warnings.append(f'Ошибок удаления старых копий — {failures}')


async def _fits(client: BaseClient, target: S3Target, key: str, size: int, warnings: list[str]) -> bool:
    limit = target.limit_gb * 1024**3
    try:
        used, objects = await run_file_operation(_snapshot, client, target)
        if used + size <= limit:
            return True
        keep = target.retain_days
        if not keep or (target.retain_unit == 'count' and keep == 1):
            return False
        if target.retain_unit == 'count':
            # Резервируем место для новой копии, сохраняя хотя бы одну до успешной загрузки.
            keep -= 1
        keys = _old_keys(target, objects, key, keep)
        if not keys:
            return False
        await _remove(client, target, keys, warnings)
        used, _ = await run_file_operation(_snapshot, client, target)
        return used + size <= limit
    except Exception:
        warnings.append('Не удалось проверить занимаемый объём')
        return True


async def _rotate(client: BaseClient, target: S3Target, key: str, warnings: list[str]) -> None:
    try:
        _, objects = await run_file_operation(_snapshot, client, target)
        await _remove(client, target, _old_keys(target, objects, key, target.retain_days), warnings)
    except Exception:
        warnings.append('Не удалось выполнить ротацию')


async def _upload_one(archive: Path, target: S3Target) -> DeliveryResult:
    cleanup = ExitStack()
    key = _prefix(target) + archive.name
    warnings: list[str] = []
    try:
        client = await run_file_operation(_client, target, cleanup)
        if target.limit_gb:
            size = (await run_file_operation(archive.stat)).st_size
            if not await _fits(client, target, key, size, warnings):
                warnings.append('Недостаточно места в хранилище')
                return DeliveryResult(target.name, False, '. '.join(warnings))

        for attempt in range(1, 4):
            try:
                await run_file_operation(client.upload_file, str(archive), target.bucket, key)
                break
            except Exception:
                if attempt == 3:
                    warnings.append('Три попытки загрузки завершились ошибкой')
                    return DeliveryResult(target.name, False, '. '.join(warnings))
                await sleep(30)

        if target.retain_days:
            await _rotate(client, target, key, warnings)
        return DeliveryResult(target.name, True, '. '.join(warnings))
    finally:
        with suppress(Exception):
            await run_file_operation(cleanup.close)


async def upload_to_s3(archive: Path, targets: list[S3Target]) -> list[DeliveryResult]:
    """Последовательно загружает зашифрованный ZIP и возвращает результат для каждого хранилища."""
    results = []
    # При одинаковом LastModified параллельные ротации могут удалить копии друг друга.
    async with _upload_lock:
        for target in targets:
            try:
                result = await _upload_one(archive, target)
            except Exception:
                result = DeliveryResult(target.name, False, 'Ошибка подготовки загрузки')
            results.append(result)
    return results
