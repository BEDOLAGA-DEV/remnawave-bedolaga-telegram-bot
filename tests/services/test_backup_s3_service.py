import asyncio
import logging
import threading
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, Mock, call

import pytest

from app import logging_config
from app.services import backup_s3_service as s3
from app.services.backup_s3_config import DeliveryResult, S3Target


GIB = 1024**3
OLD = 'backup_20251201_120000.tar.zip'
NEW = 'backup_20301201_120000.zip'


def target(**overrides):
    options = {
        'name': 'main',
        'bucket': 'backups',
        'access_key': 'test-access',
        'secret_key': 'test-secret',
        'endpoint': 'https://storage.example.org',
        'region': 'us-east-1',
        'prefix': 'bot',
        'retain_unit': 'days',
        'retain_days': 0,
        'limit_gb': 0,
    }
    return S3Target(_env_file=None, _env_prefix='TEST_ISOLATED_S3_', **(options | overrides))


@pytest.fixture
def archive(tmp_path):
    path = tmp_path / 'backup_20270102_030000.tar.zip'
    path.write_bytes(b'data')
    return path


@pytest.fixture
def sdk(monkeypatch):
    session = Mock()
    monkeypatch.setattr(s3.boto3.session, 'Session', lambda: session)
    pause = AsyncMock()
    monkeypatch.setattr(s3, 'sleep', pause)
    return session.client, session.client.return_value, pause


async def test_client_options_and_no_listing_without_limit_or_retention(sdk, archive):
    factory, client, pause = sdk
    assert await s3.upload_to_s3(archive, []) == []
    factory.assert_not_called()
    assert await s3.upload_to_s3(archive, [target()]) == [DeliveryResult('main', True)]
    options = factory.call_args.kwargs
    assert factory.call_args.args == ('s3',)
    assert options['aws_access_key_id'] == 'test-access'
    assert options['aws_secret_access_key'] == 'test-secret'
    assert options['endpoint_url'] == 'https://storage.example.org'
    assert options['region_name'] == 'us-east-1'
    config = options['config']
    assert config.request_checksum_calculation == config.response_checksum_validation == 'when_required'
    assert 0 < config.connect_timeout <= 10
    assert 0 < config.read_timeout <= 120
    assert config.retries['total_max_attempts'] == 1
    client.upload_file.assert_called_once_with(str(archive), 'backups', 'bot/' + archive.name)
    client.get_paginator.assert_not_called()
    client.close.assert_called_once()
    pause.assert_not_awaited()


async def test_three_attempts_do_not_repeat_other_targets(sdk, archive, caplog):
    factory, first, pause = sdk
    second = Mock()
    factory.side_effect = [first, second]
    first.upload_file.side_effect = RuntimeError('test-secret')
    results = await s3.upload_to_s3(archive, [target(), target(name='reserve', prefix='', endpoint=None)])
    assert [r.uploaded for r in results] == [False, True]
    assert 'test-secret' not in repr(results) + caplog.text
    assert first.upload_file.call_count == 3
    assert pause.await_args_list == [call(30), call(30)]
    first.get_paginator.assert_not_called()
    second.upload_file.assert_called_once_with(str(archive), 'backups', archive.name)
    assert factory.call_args.kwargs['endpoint_url'] is None
    assert factory.call_args.kwargs['config'].ignore_configured_endpoint_urls is True


async def test_retry_stops_on_success(sdk, archive):
    _, client, pause = sdk
    client.upload_file.side_effect = [OSError, None]
    assert (await s3.upload_to_s3(archive, [target()]))[0].uploaded
    pause.assert_awaited_once_with(30)
    assert client.upload_file.call_count == 2


async def test_cancel_waits_for_current_reader_without_retry(sdk, archive):
    _, client, pause = sdk
    started, release, finished = threading.Event(), threading.Event(), threading.Event()

    def hold_file(*args):
        started.set()
        release.wait(5)
        finished.set()
        raise OSError

    client.upload_file.side_effect = hold_file
    job = asyncio.create_task(s3.upload_to_s3(archive, [target(), target(name='reserve')]))
    try:
        assert await asyncio.to_thread(started.wait, 2)
        job.cancel()
        await asyncio.sleep(0)
        assert not job.done()
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await job
    assert finished.is_set()
    client.upload_file.assert_called_once()
    pause.assert_not_awaited()
    client.close.assert_called_once()


async def test_cancellation_during_client_creation_still_closes_it(sdk, archive):
    factory, client, _ = sdk
    started, release = threading.Event(), threading.Event()

    def connect(*args, **kwargs):
        started.set()
        release.wait(5)
        return client

    factory.side_effect = connect
    job = asyncio.create_task(s3.upload_to_s3(archive, [target()]))
    try:
        assert await asyncio.to_thread(started.wait, 2)
        job.cancel()
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await job
    client.close.assert_called_once()
    client.upload_file.assert_not_called()


def test_sdk_debug_records_are_suppressed_even_with_debug_root(monkeypatch):
    loggers = logging.Manager(logging.RootLogger(logging.DEBUG))
    with monkeypatch.context() as patch:
        patch.setattr(logging, 'getLogger', loggers.getLogger)
        logging_config._configure_noisy_loggers()
    assert loggers.getLogger('app').isEnabledFor(logging.DEBUG)
    for name in ('botocore.endpoint', 'boto3.s3.transfer', 's3transfer.tasks'):
        assert not loggers.getLogger(name).isEnabledFor(logging.DEBUG)


async def test_client_setup_failure_does_not_skip_other_targets(sdk, archive, caplog):
    factory, client, pause = sdk
    factory.side_effect = [RuntimeError('test-secret'), client]
    results = await s3.upload_to_s3(archive, [target(), target(name='reserve', bucket='other')])
    assert not results[0].uploaded and results[0].detail
    assert results[1] == DeliveryResult('reserve', True)
    assert 'test-secret' not in repr(results) + caplog.text
    client.upload_file.assert_called_once_with(str(archive), 'other', 'bot/' + archive.name)
    client.close.assert_called_once()
    pause.assert_not_awaited()


def item(name, *, days=0, size=1, prefix='bot/', modified=None):
    return {
        'Key': prefix + name,
        'Size': size,
        'LastModified': modified or datetime.now(UTC) - timedelta(days=days),
    }


def page(*items, more=False):
    return {'Contents': list(items), 'IsTruncated': more}


def listing(client, *scans):
    paginator = client.get_paginator.return_value
    paginator.paginate.side_effect = scans
    return paginator.paginate


@pytest.mark.parametrize('limit_gb', [1, 0], ids=['preflight', 'rotation'])
async def test_cancel_during_listing_never_starts_cleanup(sdk, archive, limit_gb):
    _, client, _ = sdk
    started, release = threading.Event(), threading.Event()

    def delayed_listing():
        started.set()
        release.wait(5)
        yield page(item(OLD, days=31, size=GIB))

    listing(client, delayed_listing())
    job = asyncio.create_task(s3.upload_to_s3(archive, [target(limit_gb=limit_gb, retain_days=30)]))
    try:
        assert await asyncio.to_thread(started.wait, 2)
        job.cancel()
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await job
    client.delete_object.assert_not_called()
    assert client.upload_file.call_count == (0 if limit_gb else 1)
    client.close.assert_called_once()


async def test_cancel_during_delete_finishes_only_current_request(sdk, archive):
    _, client, _ = sdk
    started, release = threading.Event(), threading.Event()

    def delayed_delete(**kwargs):
        started.set()
        release.wait(5)

    listing(client, [page(item(OLD, days=31), item(NEW, days=31))])
    client.delete_object.side_effect = delayed_delete
    job = asyncio.create_task(s3.upload_to_s3(archive, [target(retain_days=30)]))
    try:
        assert await asyncio.to_thread(started.wait, 2)
        job.cancel()
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await job
    client.delete_object.assert_called_once()
    client.close.assert_called_once()


async def test_overlapping_uploads_keep_one_copy_on_timestamp_tie(sdk, archive):
    _, client, _ = sdk
    second = archive.with_name(NEW)
    second.write_bytes(b'next')
    options = target(retain_unit='count', retain_days=1)
    timestamp = datetime.now(UTC)
    keys = set()
    barrier = threading.Barrier(2, timeout=0.2)

    def sync_if_parallel():
        # При параллельной ротации оба запуска видят обе копии до начала удаления.
        try:
            barrier.wait()
        except threading.BrokenBarrierError:
            pass

    def upload(path, bucket, key):
        keys.add(key)
        sync_if_parallel()

    def scan(**kwargs):
        snapshot = page(*(item(key, prefix='', modified=timestamp) for key in keys))
        sync_if_parallel()
        return [snapshot]

    client.upload_file.side_effect = upload
    client.get_paginator.return_value.paginate.side_effect = scan
    client.delete_object.side_effect = lambda **kwargs: keys.discard(kwargs['Key'])

    results = await asyncio.gather(s3.upload_to_s3(archive, [options]), s3.upload_to_s3(second, [options]))
    assert results == [[DeliveryResult('main', True)], [DeliveryResult('main', True)]]
    assert keys == {'bot/' + second.name}


async def test_count_uses_all_pages_and_protects_current_on_tie(sdk, archive):
    _, client, _ = sdk
    same_time = datetime.now(UTC)
    read = listing(
        client,
        [
            page(item(OLD, days=8), item(NEW, modified=same_time), more=True),
            page(
                item(archive.name, modified=same_time),
                item('nested/' + OLD, days=90),
                item(OLD, days=90, prefix='bot2/'),
                item('x' + OLD, days=90),
                item(OLD + '.bak', days=90),
                item('manual.zip', days=90),
            ),
        ],
    )
    result = await s3.upload_to_s3(archive, [target(retain_unit='count', retain_days=1)])
    assert result == [DeliveryResult('main', True)]
    client.get_paginator.assert_called_once_with('list_objects_v2')
    read.assert_called_once_with(Bucket='backups', Prefix='bot/')
    assert {c.kwargs['Key'] for c in client.delete_object.call_args_list} == {'bot/' + OLD, 'bot/' + NEW}
    assert client.delete_object.call_count == 2


async def test_days_in_bucket_root(sdk, archive):
    _, client, _ = sdk
    read = listing(client, [page(item(OLD, days=31, prefix=''), item(NEW, days=29, prefix=''))])
    assert (await s3.upload_to_s3(archive, [target(prefix='', retain_days=30)]))[0].uploaded
    read.assert_called_once_with(Bucket='backups', Prefix='')
    client.delete_object.assert_called_once_with(Bucket='backups', Key=OLD)


@pytest.mark.parametrize(('unit', 'keep', 'excess'), [('days', 0, 0), ('days', 0, 1), ('count', 1, 1)])
async def test_limit_counts_nested_files_and_preserves_last_copy(sdk, archive, unit, keep, excess):
    _, client, _ = sdk
    listing(client, [page(item(OLD, days=40, size=1), item('nested/data', size=GIB - 5 + excess))])
    options = target(limit_gb=1, retain_unit=unit, retain_days=keep)
    result = (await s3.upload_to_s3(archive, [options]))[0]
    assert result.uploaded == (excess == 0)
    assert client.upload_file.call_count == int(excess == 0)
    client.delete_object.assert_not_called()
    if excess:
        assert 'места' in result.detail


@pytest.mark.parametrize(('unit', 'keep'), [('count', 2), ('days', 30)])
async def test_preclean_then_remeasure_and_no_postclean_after_failure(sdk, archive, unit, keep):
    _, client, _ = sdk
    old, fresh = item(OLD, days=31, size=GIB), item(NEW, days=1)
    read = listing(client, [page(old, fresh)], [page(fresh)])
    client.upload_file.side_effect = OSError
    result = await s3.upload_to_s3(archive, [target(limit_gb=1, retain_unit=unit, retain_days=keep)])
    assert not result[0].uploaded
    assert read.call_count == 2
    assert client.upload_file.call_count == 3
    client.delete_object.assert_called_once_with(Bucket='backups', Key='bot/' + OLD)
    methods = [m[0] for m in client.method_calls]
    assert methods.index('delete_object') < methods.index('upload_file')


async def test_exact_limit_with_retention_only_deletes_after_success(sdk, archive):
    _, client, _ = sdk
    old = item(OLD, days=31, size=GIB - 4)
    read = listing(client, [page(old)], [page(old, item(archive.name))])
    result = await s3.upload_to_s3(archive, [target(limit_gb=1, retain_days=30)])
    assert result == [DeliveryResult('main', True)]
    assert read.call_count == 2
    client.delete_object.assert_called_once_with(Bucket='backups', Key='bot/' + OLD)
    methods = [m[0] for m in client.method_calls]
    assert methods.index('upload_file') < methods.index('delete_object')


async def test_still_over_limit_after_deletion(sdk, archive):
    _, client, _ = sdk
    foreign = item('data', size=GIB)
    listing(client, [page(item(OLD, days=31), foreign)], [page(foreign)])
    result = await s3.upload_to_s3(archive, [target(limit_gb=1, retain_days=30)])
    assert not result[0].uploaded
    assert 'места' in result[0].detail
    client.upload_file.assert_not_called()
    client.delete_object.assert_called_once_with(Bucket='backups', Key='bot/' + OLD)


async def test_long_retention_does_not_bypass_known_limit(sdk, archive):
    _, client, _ = sdk
    full = page(item(OLD, days=31, size=GIB))
    read = listing(client, [full])
    result = await s3.upload_to_s3(archive, [target(limit_gb=1, retain_days=10**10)])
    assert not result[0].uploaded
    assert 'места' in result[0].detail
    read.assert_called_once()
    client.delete_object.assert_not_called()
    client.upload_file.assert_not_called()


async def test_incomplete_listing_never_deletes_and_does_not_block_upload(sdk, archive):
    _, client, _ = sdk

    def broken():
        yield page(item(OLD, days=45, size=GIB), more=True)
        raise RuntimeError('test-secret')

    listing(client, broken(), [page(item(OLD, days=45), more=True)])
    result = (await s3.upload_to_s3(archive, [target(limit_gb=1, retain_days=30)]))[0]
    assert result.uploaded and result.detail
    assert 'test-secret' not in result.detail
    client.upload_file.assert_called_once()
    client.delete_object.assert_not_called()


async def test_delete_failure_keeps_success_and_reports_warning(sdk, archive):
    _, client, _ = sdk
    listing(client, [page(item(OLD, days=31))])
    client.delete_object.side_effect = RuntimeError('test-secret')
    result = (await s3.upload_to_s3(archive, [target(retain_days=30)]))[0]
    assert result.uploaded and result.detail
    assert 'test-secret' not in result.detail
    client.upload_file.assert_called_once()
