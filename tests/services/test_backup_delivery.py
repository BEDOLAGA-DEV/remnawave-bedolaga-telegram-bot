import asyncio
import io
import json
import tarfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
import pyzipper
from structlog.testing import capture_logs

from app.config import settings
from app.logging_config import _auto_capture_exc_info
from app.services import backup_service as module
from app.services.backup_s3_config import DeliveryResult
from app.webapi.background.backup_tasks import BackupTaskManager, BackupTaskState


@pytest.fixture
def delivery(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, 'BACKUP_LOCATION', str(tmp_path / 'data' / 'backups'))
    monkeypatch.setattr(settings, 'BACKUP_SEND_CHAT_ID', '-100123')
    monkeypatch.setattr(settings, 'BACKUP_SEND_TOPIC_ID', 42)
    monkeypatch.setattr(settings, 'BACKUP_SEND_ENABLED', True)
    monkeypatch.setattr(settings, 'BACKUP_S3_ENABLED', True)
    monkeypatch.setattr(settings, 'BACKUP_ARCHIVE_PASSWORD', 'only-for-test')
    service = module.BackupService(bot=AsyncMock())
    service._collect_database_overview = AsyncMock(return_value={'tables_count': 4, 'total_records': 25})
    service._dump_database = AsyncMock(return_value={'type': 'postgresql'})
    service._collect_files = AsyncMock(return_value=[])
    service._collect_data_snapshot = AsyncMock(return_value={})
    service._send_backup_notification = AsyncMock()
    loader = MagicMock(return_value=([SimpleNamespace(name='west')], []))
    uploader = AsyncMock(return_value=[DeliveryResult('west', True)])
    monkeypatch.setattr(module, 'load_s3_targets', loader, raising=False)
    monkeypatch.setattr(module, 'upload_to_s3', uploader, raising=False)
    return service, loader, uploader


@pytest.mark.asyncio
@pytest.mark.parametrize(('tg', 's3'), [(False, False), (True, False), (False, True), (True, True)])
@pytest.mark.parametrize('compress', [True, False])
async def test_delivery_matrix(delivery, monkeypatch, tg, s3, compress):
    service, loader, uploader = delivery
    monkeypatch.setattr(settings, 'BACKUP_SEND_ENABLED', tg)
    monkeypatch.setattr(settings, 'BACKUP_S3_ENABLED', s3)
    received = {}
    paths = []

    async def telegram(**kwargs):
        assert (kwargs['chat_id'], kwargs['message_thread_id']) == (-100123, 42)
        path = Path(kwargs['document'].path)
        paths.append(path)
        received['tg'] = await asyncio.to_thread(path.read_bytes)

    async def s3_upload(archive, targets):
        assert targets == loader.return_value[0]
        paths.append(archive)
        received['s3'] = await asyncio.to_thread(archive.read_bytes)
        return [DeliveryResult('west', True)]

    service.bot.send_document.side_effect = telegram
    uploader.side_effect = s3_upload
    encrypt = AsyncMock(wraps=service._create_password_protected_archive)
    monkeypatch.setattr(service, '_create_password_protected_archive', encrypt)
    success, message, filename = await service.create_backup(created_by=9, compress=compress)
    assert success and filename and 'S3' not in message and 'Telegram' not in message
    local = Path(filename)
    assert local.name.endswith('.tar.gz' if compress else '.tar')
    assert set(received) == {name for name, enabled in [('tg', tg), ('s3', s3)] if enabled}
    service._send_backup_notification.assert_awaited_once()
    event, report, reported_file = service._send_backup_notification.await_args.args
    assert reported_file == filename
    if s3:
        assert event == 'delivery' and message in report and '✅ west' in report
        assert ('✅ Telegram' in report) == tg
    else:
        assert (event, report) == ('success', message)
    assert loader.call_count == int(s3)
    assert encrypt.await_count == int(tg or s3)
    assert len(set(received.values())) == int(tg or s3)
    assert len(set(paths)) == int(tg or s3)
    assert all(p.parent != local.parent and p.name == local.stem + '.zip' for p in paths)
    for path in paths:
        assert not await asyncio.to_thread(path.exists)
    assert [item['filename'] for item in await service.get_backup_list()] == [local.name]
    with tarfile.open(local) as tar:
        metadata = json.load(tar.extractfile('metadata.json'))
        assert metadata['created_by'] == 9
        assert not any('s3' in key.lower() for key in metadata['settings'])
        assert 'only-for-test' not in json.dumps(metadata)
    for payload in received.values():
        with pyzipper.AESZipFile(io.BytesIO(payload)) as archive:
            assert archive.namelist() == [local.name]
            with pytest.raises(RuntimeError):
                archive.read(local.name)
            archive.setpassword(b'only-for-test')
            assert archive.read(local.name) == await asyncio.to_thread(local.read_bytes)


@pytest.mark.asyncio
@pytest.mark.parametrize('fault', ['password', 'zip'])
async def test_encryption_failure_keeps_local_copy(delivery, monkeypatch, fault):
    service, _, uploader = delivery
    if fault == 'password':
        monkeypatch.setattr(settings, 'BACKUP_ARCHIVE_PASSWORD', ' ')
    else:
        monkeypatch.setattr(service, '_create_password_protected_archive', AsyncMock(return_value=None))
    ok, _, path = await service.create_backup()
    assert ok and await asyncio.to_thread(Path(path).is_file)
    service.bot.send_document.assert_not_awaited()
    uploader.assert_not_awaited()
    service._send_backup_notification.assert_awaited_once()
    assert service._send_backup_notification.await_args.args[0] == 'error'


@pytest.mark.asyncio
async def test_no_local_archive_no_delivery(delivery):
    service, loader, uploader = delivery
    service._dump_database.side_effect = RuntimeError('test dump failure')
    ok, _, path = await service.create_backup()
    assert not ok and path is None
    loader.assert_not_called()
    uploader.assert_not_awaited()
    service.bot.send_document.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('fault', ['telegram', 's3', 'configuration'])
async def test_one_channel_failing_does_not_cancel_the_other(delivery, fault):
    service, loader, uploader = delivery
    failure = RuntimeError('unredacted-test-secret')
    if fault == 'telegram':
        service.bot.send_document.side_effect = failure
    elif fault == 's3':
        uploader.side_effect = failure
    else:
        loader.side_effect = failure
    ok, message, path = await service.create_backup()
    assert ok and await asyncio.to_thread(Path(path).is_file)
    assert service.bot.send_document.await_count == 1
    assert uploader.await_count == int(fault != 'configuration')
    service._send_backup_notification.assert_awaited_once()
    event, report, _ = service._send_backup_notification.await_args.args
    assert event == 'error' and 'Telegram' in report and '❌' in report
    assert ('west' if fault == 'telegram' else 'S3') in report
    assert 'unredacted-test-secret' not in message + report
    sent = Path(service.bot.send_document.await_args.kwargs['document'].path)
    assert not await asyncio.to_thread(sent.exists)


@pytest.mark.asyncio
async def test_s3_start_does_not_wait_for_telegram(delivery):
    service, _, uploader = delivery
    started = asyncio.Event()
    release = asyncio.Event()

    async def wait_for_s3(**kwargs):
        started.set()
        await release.wait()

    async def upload(archive, targets):
        await started.wait()
        release.set()
        return [DeliveryResult('east', True), DeliveryResult('west', False, 'Нет места')]

    service.bot.send_document.side_effect = wait_for_s3
    uploader.side_effect = upload
    async with asyncio.timeout(5):
        ok, _, _ = await service.create_backup()
    assert ok and release.is_set()
    event, report, _ = service._send_backup_notification.await_args.args
    assert event == 'error' and 'east' in report and 'west' in report and 'Нет места' in report


@pytest.mark.asyncio
async def test_web_task_without_bot(delivery, monkeypatch):
    from app.webapi.background import backup_tasks

    service, _, uploader = delivery
    service.bot = None
    monkeypatch.setattr(settings, 'BACKUP_SEND_CHAT_ID', None)
    monkeypatch.setattr(backup_tasks, 'backup_service', service)
    state = BackupTaskState(task_id='local', created_by=7)
    await BackupTaskManager()._run_task(state)
    assert state.status == 'completed' and state.file_path and 'S3' not in state.message
    uploader.assert_awaited_once()
    service._send_backup_notification.assert_not_awaited()


@pytest.mark.asyncio
async def test_cancel_releases_temporary_archive(delivery):
    service, _, uploader = delivery
    reading = asyncio.Event()
    read_finished = asyncio.Event()
    paths = []

    async def upload(archive, targets):
        paths.append(archive)
        reading.set()
        try:
            await asyncio.Event().wait()
        finally:
            assert await asyncio.to_thread(archive.exists)
            read_finished.set()

    uploader.side_effect = upload
    async with asyncio.timeout(5):
        task = asyncio.create_task(service.create_backup())
        try:
            await reading.wait()
        finally:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
    assert read_finished.is_set() and not await asyncio.to_thread(paths[0].exists)
    assert len(await service.get_backup_list()) == 1


@pytest.mark.asyncio
async def test_report_escapes_once_and_logs_safe_failure(delivery, monkeypatch):
    from app.services.admin_notification_service import AdminNotificationService, NotificationCategory

    service, _, uploader = delivery
    del service._send_backup_notification
    monkeypatch.setattr(settings, 'ADMIN_NOTIFICATIONS_ENABLED', True)
    monkeypatch.setattr(settings, 'ADMIN_NOTIFICATIONS_CHAT_ID', '-100123')
    notify = AsyncMock()
    monkeypatch.setattr(AdminNotificationService, 'send_admin_notification', notify)
    uploader.return_value = [DeliveryResult('A<B & C', True, 'Ротация недоступна')]
    await service.create_backup()
    notify.assert_awaited_once()
    assert notify.await_args.kwargs['category'] == NotificationCategory.INFRASTRUCTURE
    report = notify.await_args.args[0]
    assert 'A&lt;B &amp; C' in report and 'Ротация недоступна' in report
    assert 'A<B' not in report and '&amp;lt;' not in report

    uploader.side_effect = RuntimeError('private-test-token')
    with capture_logs(processors=[_auto_capture_exc_info]) as records:
        await service.create_backup()
    assert 'private-test-token' not in repr(records)
    assert 'private-test-token' not in repr(notify.await_args)
    assert any(log['log_level'] == 'warning' and log.get('detail') == 'Сбой S3' for log in records)


@pytest.mark.asyncio
async def test_scheduler_uses_same_delivery(delivery, monkeypatch):
    from datetime import UTC, datetime, timedelta

    service, _, uploader = delivery
    monkeypatch.setattr(settings, 'BACKUP_AUTO_ENABLED', True)

    async def finish_after_upload(archive, targets):
        monkeypatch.setattr(settings, 'BACKUP_AUTO_ENABLED', False)
        return [DeliveryResult('west', True)]

    uploader.side_effect = finish_after_upload
    async with asyncio.timeout(5):
        await service._auto_backup_loop(datetime.now(UTC) - timedelta(seconds=1))
    uploader.assert_awaited_once()
    service.bot.send_document.assert_awaited_once()


@pytest.mark.asyncio
async def test_invalid_chat_does_not_skip_valid_s3_targets(delivery, monkeypatch):
    service, loader, uploader = delivery
    monkeypatch.setattr(settings, 'BACKUP_SEND_CHAT_ID', 'invalid')
    loader.return_value = ([SimpleNamespace(name='west')], [DeliveryResult('S3 #1', False, 'Ошибка настройки')])

    ok, _, path = await service.create_backup()

    assert ok and path
    service.bot.send_document.assert_not_awaited()
    uploader.assert_awaited_once()
    service._send_backup_notification.assert_awaited_once()
    event, report, _ = service._send_backup_notification.await_args.args
    assert event == 'error'
    assert '❌ S3 #1' in report and '❌ Telegram' in report and '✅ west' in report


@pytest.mark.asyncio
async def test_zip_write_error_removes_partial_output(delivery, monkeypatch):
    service, _, uploader = delivery
    partial = []

    def fail_write(archive, *args, **kwargs):
        partial.append(Path(archive.filename))
        raise OSError('private-test-password')

    monkeypatch.setattr(pyzipper.AESZipFile, 'write', fail_write)
    with capture_logs(processors=[_auto_capture_exc_info]) as records:
        ok, message, path = await service.create_backup()

    assert ok and await asyncio.to_thread(Path(path).is_file)
    assert len(partial) == 1 and not await asyncio.to_thread(partial[0].exists)
    service.bot.send_document.assert_not_awaited()
    uploader.assert_not_awaited()
    assert 'private-test-password' not in repr(records) + message + repr(service._send_backup_notification.await_args)


@pytest.mark.asyncio
async def test_telegram_only_api_failure_keeps_original_notification(delivery, monkeypatch):
    service, _, uploader = delivery
    monkeypatch.setattr(settings, 'BACKUP_S3_ENABLED', False)
    service.bot.send_document.side_effect = RuntimeError('private-test-token')
    with capture_logs(processors=[_auto_capture_exc_info]) as records:
        ok, message, path = await service.create_backup()

    assert ok and path
    uploader.assert_not_awaited()
    service._send_backup_notification.assert_awaited_once_with('success', message, path)
    assert 'private-test-token' not in repr(records) + message


@pytest.mark.asyncio
async def test_failed_notification_does_not_change_local_success(delivery, monkeypatch):
    from app.services.admin_notification_service import AdminNotificationService

    service, _, uploader = delivery
    del service._send_backup_notification
    monkeypatch.setattr(settings, 'ADMIN_NOTIFICATIONS_ENABLED', True)
    monkeypatch.setattr(settings, 'ADMIN_NOTIFICATIONS_CHAT_ID', '-100123')
    notify = AsyncMock(side_effect=RuntimeError('private-test-token'))
    monkeypatch.setattr(AdminNotificationService, 'send_admin_notification', notify)
    with capture_logs(processors=[_auto_capture_exc_info]) as records:
        ok, message, path = await service.create_backup()

    assert ok and await asyncio.to_thread(Path(path).is_file)
    assert 'private-test-token' not in repr(records) + message
    notify.assert_awaited_once()
    uploader.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize('s3', [True, False])
async def test_temporary_directory_failure_reports_skipped_channels(delivery, monkeypatch, s3):
    service, _, uploader = delivery
    monkeypatch.setattr(settings, 'BACKUP_S3_ENABLED', s3)
    temporary_directory = module.tempfile.TemporaryDirectory

    def fail_delivery_directory(*args, **kwargs):
        if kwargs.get('prefix') == 'bedolaga-delivery-':
            raise OSError('private-test-token')
        return temporary_directory(*args, **kwargs)

    monkeypatch.setattr(module.tempfile, 'TemporaryDirectory', fail_delivery_directory)
    with capture_logs(processors=[_auto_capture_exc_info]) as records:
        ok, message, path = await service.create_backup()

    assert ok and await asyncio.to_thread(Path(path).is_file)
    service.bot.send_document.assert_not_awaited()
    uploader.assert_not_awaited()
    event, report, _ = service._send_backup_notification.await_args.args
    assert event == 'error' and 'зашифрованный архив' in report
    if s3:
        assert '❌ Telegram' in report and '❌ west' in report
    assert 'private-test-token' not in repr(records) + message + report


@pytest.mark.asyncio
@pytest.mark.parametrize('compress', [True, False])
async def test_same_second_backups_keep_distinct_archives(delivery, monkeypatch, compress):
    from datetime import UTC, datetime

    class FixedClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2027, 1, 2, 12, 0, 0, tzinfo=UTC).astimezone(tz)

    service, _, uploader = delivery
    monkeypatch.setattr(module, 'datetime', FixedClock)
    monkeypatch.setattr(settings, 'BACKUP_SEND_ENABLED', False)
    first, second = await asyncio.gather(
        service.create_backup(created_by=1, compress=compress), service.create_backup(created_by=2, compress=compress)
    )
    assert first[0] and second[0]
    assert first[2] != second[2]
    sent = {call.args[0].name for call in uploader.await_args_list}
    for owner, (_, _, name) in enumerate((first, second), 1):
        assert Path(name).stem + '.zip' in sent
        with tarfile.open(name) as archive:
            assert json.load(archive.extractfile('metadata.json'))['created_by'] == owner


@pytest.mark.asyncio
async def test_local_rotation_waits_until_previous_zip_is_ready(delivery, monkeypatch):
    service, _, uploader = delivery
    service._settings.max_backups_keep = 1
    monkeypatch.setattr(settings, 'BACKUP_SEND_ENABLED', False)
    encrypt = service._create_password_protected_archive
    reading = asyncio.Event()
    release = asyncio.Event()

    async def hold_first_archive(*args):
        reading.set()
        await release.wait()
        return await encrypt(*args)

    monkeypatch.setattr(service, '_create_password_protected_archive', hold_first_archive)
    async with asyncio.timeout(10), asyncio.TaskGroup() as jobs:
        first = jobs.create_task(service.create_backup(created_by=1))
        await reading.wait()
        second = jobs.create_task(service.create_backup(created_by=2))
        await asyncio.sleep(0)
        started = service._collect_database_overview.await_count
        release.set()

    assert started == 1
    assert first.result()[0] and second.result()[0]
    assert uploader.await_count == 2
    assert len(await service.get_backup_list()) == 1
