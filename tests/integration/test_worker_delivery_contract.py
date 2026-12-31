"""离线交付契约：真实编排、Worker、SQLite、轮询投影与 Webhook 发送。"""

import asyncio
import json
from datetime import timedelta
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from fastapi import FastAPI
from httpx import AsyncClient

from src.api.routes import get_task_service, router
from src.config import get_settings
from src.core.downloader import DownloadError, _AudioDownloadResult, _InfoExtractionResult
from src.core.ip_ban_models import IPBanLevel
from src.core.worker import DownloadWorker
from src.db.models import ErrorCode, FileType, RETRY_CONFIG, RETRY_QUEUE_PRIORITY, Task, TaskStatus, VideoInfo
from src.downloaders.exceptions import AllDownloadersFailed, DownloaderError, DownloaderNotAvailable
from src.downloaders.manager import DownloaderManager
from src.downloaders.models import DownloaderResult, VideoMetadata
from src.services.callback_service import CallbackService
from src.services.subtitle_policy import SubtitleProvenance
from src.services.task_service import TaskService


VIDEO = 'dQw4w9WgXcQ'
URL = f'https://www.youtube.com/watch?v={VIDEO}'
PRIVATE_DETAIL = 'https://example.invalid/?key=synthetic-private-detail'


@pytest.fixture
def stack(test_db, test_settings, file_service):
    test_settings.dry_run = False
    test_settings.audio_download_priority = 'ytdlp'
    test_settings.transcript_only_priority = 'ytdlp'
    test_settings.metadata_priority = test_settings.downloader_priority = 'ytdlp'
    test_settings.circuit_breaker_enabled = False
    manager = DownloaderManager(test_settings, test_db)
    (ytdlp,) = manager.downloaders
    ytdlp.fetch_metadata = AsyncMock(return_value={'live_broadcast_content': 'none'})
    tasks = TaskService(test_db, test_settings, file_service, manager)
    worker = DownloadWorker(
        test_db, test_settings, tasks, file_service, CallbackService(test_db),
        AsyncMock(), downloader_manager=manager,
    )
    worker._get_adaptive_wait_time = Mock(return_value=0)
    return worker, ytdlp


def candidate(name, error=None):
    async def deliver(*, output_dir, include_audio, include_transcript, **kwargs):
        if error:
            raise error
        audio = output_dir / 'test.m4a' if include_audio else None
        transcript = output_dir / 'test.en.srt' if include_transcript else None
        for path in (audio, transcript):
            if path:
                path.write_bytes(b'fixture')
        return DownloaderResult(
            True, name, VideoMetadata(VIDEO), audio, transcript, bool(transcript),
            subtitle_provenance=SubtitleProvenance('en', False, 'en', 'audio_language_match') if transcript else None,
        )

    downloader = Mock(
        supports_resource_download=True, is_available=True,
        download_resources=AsyncMock(side_effect=deliver),
        fetch_metadata=AsyncMock(return_value={'live_broadcast_content': 'none'}),
        should_retry=Mock(return_value=False),
    )
    downloader.name = name
    return downloader


async def run_task(worker, *, audio=True, transcript=True, retries=1):
    task = Task(
        id='contract', video_id=VIDEO, video_url=URL, status=TaskStatus.PENDING,
        include_audio=audio, include_transcript=transcript, retry_count=retries,
        callback_url='https://callback.invalid/hook',
    )
    await worker.db.create_task(task)
    for _ in range(retries):
        await worker.db.increment_retry_count(task.id)
    await worker.task_service.requeue_task(task.id, priority=1)
    worker._running = True
    await worker._process_next_task()
    await asyncio.gather(*worker._callback_tasks)
    saved = await worker.db.get_task(task.id)
    assert saved is not None
    return saved


@pytest.fixture
def webhook(monkeypatch, stack):
    worker, _ = stack
    bodies = asyncio.Queue()
    original = httpx.AsyncClient

    def receive(request):
        assert str(request.url) == 'https://callback.invalid/hook'
        bodies.put_nowait(request.content)
        return httpx.Response(204)

    monkeypatch.setattr(httpx, 'AsyncClient', lambda **kw: original(transport=httpx.MockTransport(receive), **kw))
    return bodies


@pytest.mark.asyncio
@pytest.mark.parametrize('mode', ['complete', 'complete_reused', 'audio_403', 'reused', 'empty', 'both_403', 'probe_audio_403'])
async def test_committed_delivery_is_the_webhook_and_polling_result(stack, webhook, tmp_path, mode):
    worker, ytdlp = stack
    source = tmp_path / 'cache.en.srt'
    source.write_bytes(b'fixture')
    cached = None
    if mode in {'reused', 'complete_reused'}:
        cached = await worker.file_service.create_file_record(VIDEO, FileType.TRANSCRIPT, source, upload_source='manual')
    info = VideoInfo(title='Fixture')

    async def run_audio(**kwargs):
        if mode not in {'complete', 'complete_reused'}:
            raise DownloadError(ErrorCode.RATE_LIMITED, PRIVATE_DETAIL, 403)
        return await core_download(**kwargs)

    core_download = ytdlp._downloader.download
    ytdlp._downloader.download = run_audio

    def audio_download(url, directory, progress):
        path = directory / 'test.m4a'
        path.write_bytes(b'fixture')
        return _AudioDownloadResult(info, path, VIDEO, raw_tracks())

    ytdlp._downloader._do_download = audio_download
    ytdlp._downloader._extract_info_only = Mock(return_value=_InfoExtractionResult(
        info, VIDEO, raw_tracks() if mode != 'empty' else {},
    ))
    if mode == 'both_403':
        ytdlp._downloader.extract_transcript_only = AsyncMock(side_effect=DownloadError(
            ErrorCode.RATE_LIMITED, PRIVATE_DETAIL, 403,
        ))
    ytdlp._downloader._tikhub_service.fetch_subtitle = AsyncMock(side_effect=write_caption)
    if mode == 'probe_audio_403':
        await worker.ip_ban_breaker.trigger_audio_ban()
        worker.ip_ban_breaker.banned_at -= timedelta(
            seconds=worker.settings.ip_ban_min_wait_before_retry + 1,
        )
    ban_started = worker.ip_ban_breaker.banned_at
    saved = await run_task(worker)
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_task_service] = lambda: worker.task_service
    app.dependency_overrides[get_settings] = lambda: worker.settings
    async with AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
        response = await client.get(f'/api/v1/tasks/{saved.id}', headers={'X-API-Key': worker.settings.api_key})
        assert response.status_code == 200
        polled = response.json()
    body = await asyncio.wait_for(webhook.get(), timeout=2)
    assert PRIVATE_DETAIL.encode() not in body
    published = json.loads(body)
    assert polled['status'] == published['status'] == saved.status.value
    if mode in {'empty', 'both_403'}:
        assert saved.status == TaskStatus.FAILED and not saved.partial_success
        attempts = json.loads(saved.failure_details)
        assert [(a['operation'], a['http_status_code']) for a in attempts] == (
            [('audio', 403), ('transcript', 403)] if mode == 'both_403' else [('audio', 403)]
        )
        assert PRIVATE_DETAIL not in saved.failure_details
        assert PRIVATE_DETAIL not in worker.notify_service.notify_failed.await_args.args[1]
        assert polled['result'] is None and 'result' not in published
    else:
        partial = mode in {'audio_403', 'reused', 'probe_audio_403'}
        assert saved.status == TaskStatus.COMPLETED and saved.partial_success is partial
        assert saved.transcript_file_id is not None
        assert (saved.audio_file_id is None) is partial
        assert saved.reused_transcript is (cached is not None)
        if cached:
            assert saved.transcript_file_id == cached.id
        else:
            transcript = polled['files']['transcript']
            assert transcript['language'] == 'en' and transcript['is_auto'] is True
            assert transcript['audio_language'] == 'en'
            assert transcript['decision_reason'] == 'audio_language_match'
        details = json.loads(saved.failure_details) if saved.failure_details else None
        assert details == ({
            'audio': {'success': False, 'error': {
                'code': 'RATE_LIMITED', 'message': 'Rate limited by upstream service', 'retry_count': 1,
            }},
            'transcript': {'success': True},
        } if partial else None)
        assert polled['result']['partial_success'] is partial
        assert polled['result']['failure_details'] == details
        if partial:
            assert published['result'] == polled['result']
        else:
            assert 'result' not in published
    if mode == 'probe_audio_403':
        assert worker.ip_ban_breaker.banned_at == ban_started
        assert worker.ip_ban_breaker.get_remaining_time() >= 1700
    normal = mode in {'complete', 'complete_reused'}
    level = IPBanLevel.NORMAL if normal else IPBanLevel.AUDIO_BANNED
    assert worker.ip_ban_breaker.get_current_level() == (
        IPBanLevel.FULLY_BANNED if mode == 'both_403' else level
    )
    if not normal:
        notify = worker.notify_service.send_ip_ban_notification
        notify.assert_awaited_once()
        assert notify.await_args.kwargs['level'] == ('full' if mode == 'both_403' else 'audio')


def raw_tracks():
    return {
        'formats': [{'acodec': 'opus', 'language': 'en', 'language_preference': 0}],
        'automatic_captions': {'en': [{'url': 'https://example.invalid/en?lang=en', 'ext': 'vtt'}]},
    }


async def write_caption(video_id, language_code, output_path):
    output_path.write_text('1\n00:00:00,000 --> 00:00:01,000\nFixture\n')


@pytest.mark.asyncio
@pytest.mark.parametrize('expected', [None, False, True])
async def test_ytdlp_transcript_tristate_through_worker(stack, webhook, expected):
    worker, ytdlp = stack
    info = VideoInfo(title='Fixture')
    tracks = {} if expected is False else raw_tracks()

    def audio_download(url, directory, progress):
        path = directory / 'test.m4a'
        path.write_bytes(b'fixture')
        return _AudioDownloadResult(info, path, VIDEO, tracks)

    core = ytdlp._downloader
    core._do_download = audio_download
    core._tikhub_service.fetch_subtitle = AsyncMock(
        side_effect=RuntimeError(PRIVATE_DETAIL) if expected is None else write_caption
    )
    saved = await run_task(worker)
    await asyncio.wait_for(webhook.get(), timeout=2)
    assert saved.status == TaskStatus.COMPLETED and saved.audio_file_id is not None
    resource = await worker.db.get_video_resource(VIDEO)
    assert resource.has_native_transcript is expected
    assert (saved.transcript_file_id is not None) is (expected is True)
    assert core._tikhub_service.fetch_subtitle.await_count == int(expected is not False)
    if expected is not True:
        details = json.loads(saved.failure_details)
        assert details['transcript']['error']['code'] == ('NO_TRANSCRIPT' if expected is False else 'DOWNLOAD_FAILED')
    if expected is None:
        core._extract_info_only = Mock(return_value=_InfoExtractionResult(info, VIDEO, tracks))
        with pytest.raises(AllDownloadersFailed) as exc:
            await worker.downloader_manager.download_with_fallback(URL, VIDEO, worker.settings.data_dir, False, True)
        assert exc.value.attempts[0].operation == 'transcript'
        assert exc.value.attempts[0].http_status_code is None


@pytest.mark.asyncio
async def test_ytdlp_rejects_dub_and_retranslation_then_worker_delivers_audio(stack, webhook):
    worker, ytdlp = stack
    info = VideoInfo(title='普通话访谈')
    tracks = {
        'title': info.title, 'language': 'en',
        'formats': [{'language': 'en', 'language_preference': -1, 'acodec': 'opus'}],
        'automatic_captions': {
            'en-orig': [{'url': 'https://example.invalid/captions?lang=en'}],
            'zh-Hans': [{'url': 'https://example.invalid/captions?lang=en&tlang=zh-Hans'}],
        },
    }
    core = ytdlp._downloader
    core._extract_info_only = Mock(return_value=_InfoExtractionResult(info, VIDEO, tracks))

    def download_audio(url, directory, progress):
        path = directory / 'test.m4a'
        path.write_bytes(b'fixture')
        return _AudioDownloadResult(info, path, VIDEO, tracks)

    core._do_download = download_audio
    core._tikhub_service.fetch_subtitle = AsyncMock(side_effect=AssertionError('inadmissible subtitle was requested'))
    saved = await run_task(worker, audio=False, transcript=True)
    assert saved.status == TaskStatus.COMPLETED
    assert saved.audio_file_id and saved.transcript_file_id is None
    core._tikhub_service.fetch_subtitle.assert_not_awaited()
    response = (await worker.task_service.get_task(saved.id)).model_dump(mode='json')
    assert response['result']['audio_fallback'] is True
    assert response['result']['has_transcript'] is False
    assert response['video_info'].get('audio_language') is None
    # yt-dlp path: a refused catalog leaves native-transcript presence unconfirmed.
    assert (await worker.db.get_video_resource(VIDEO)).has_native_transcript is None


@pytest.mark.asyncio
@pytest.mark.parametrize('name,status,stop,transcript,success,level', [
    ('ytdlp', 403, True, False, False, IPBanLevel.AUDIO_BANNED),
    ('cdp', 403, False, False, False, IPBanLevel.AUDIO_BANNED),
    ('cdp', 403, False, True, False, IPBanLevel.FULLY_BANNED),
    ('cdp', 503, False, False, False, IPBanLevel.NORMAL),
    ('tikhub', 403, True, False, False, IPBanLevel.NORMAL),
    ('cdp', 403, False, False, True, IPBanLevel.NORMAL),
    ('youtube_data_api', 403, False, False, False, IPBanLevel.NORMAL),
])
async def test_structured_ban_signal(stack, webhook, tmp_path, name, status, stop, transcript, success, level):
    worker, _ = stack
    manager = worker.downloader_manager
    # Message is deliberately misleading; the decision must use the fields.
    first = candidate(name, DownloaderError('403 Forbidden', http_status_code=status, stop_fallback=stop))
    last = candidate('other', None if success else DownloaderError('timeout'))
    manager.downloaders = [first, last]
    worker.settings.audio_download_priority = worker.settings.transcript_only_priority = f'{name},other'
    worker.settings.metadata_priority = name
    if name == 'youtube_data_api':
        first.supports_resource_download = False
        first.fetch_metadata.side_effect = DownloaderError('quotaExceeded', http_status_code=403)
    task = Task(id='ban', video_id=VIDEO, video_url=URL, include_audio=not transcript,
                include_transcript=transcript, status=TaskStatus.DOWNLOADING, retry_count=1)
    await worker.db.create_task(task)
    if success:
        saved = await run_task(worker, transcript=False)
        assert saved.status == TaskStatus.COMPLETED and saved.audio_downloader == 'other'
        assert 'result' not in json.loads(webhook.get_nowait())
    else:
        with pytest.raises(AllDownloadersFailed) as exc:
            await manager.download_with_fallback(URL, VIDEO, tmp_path, not transcript, transcript)
        if name != 'youtube_data_api':
            assert exc.value.attempts[0].downloader == name
            assert exc.value.attempts[0].operation == ('transcript' if transcript else 'audio')
            assert exc.value.attempts[0].http_status_code == status
            if stop:
                assert exc.value.downloader == name
                assert exc.value.http_status_code == status
                assert exc.value.operation == 'audio'
            assert last.download_resources.await_count == int(not stop)
        else:
            first.download_resources.assert_not_awaited()
            first.fetch_metadata.assert_awaited_once()
        # Cached captions keep the error handler from opening another resource chain.
        if not transcript:
            source = tmp_path / 'test.en.srt'
            source.write_bytes(b'fixture')
            await worker.file_service.create_file_record(VIDEO, FileType.TRANSCRIPT, source, upload_source='manual')
        await worker._handle_download_error(task, exc.value)
    assert worker.ip_ban_breaker.get_current_level() == level
    notify = worker.notify_service.send_ip_ban_notification
    if level == IPBanLevel.NORMAL:
        notify.assert_not_awaited()
    else:
        notify.assert_awaited_once()
        assert notify.await_args.kwargs['level'] == ('full' if transcript else 'audio')


@pytest.mark.asyncio
async def test_unavailable_scenario_does_not_escape_to_metadata_provider(stack, tmp_path):
    worker, ytdlp = stack
    worker.settings.audio_download_priority = 'cdp'
    ytdlp.download_resources = AsyncMock()
    with pytest.raises(DownloaderNotAvailable):
        await worker.downloader_manager.download_with_fallback(URL, VIDEO, tmp_path, True, False)
    ytdlp.download_resources.assert_not_awaited()
    ytdlp.fetch_metadata.assert_not_awaited()
    assert (await worker.downloader_manager.get_metadata(URL, VIDEO))['live_broadcast_content'] == 'none'
    ytdlp.fetch_metadata.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize('audio', [True, False])
@pytest.mark.parametrize('code,continues', [
    (ErrorCode.VIDEO_REGION_BLOCKED, True), (ErrorCode.VIDEO_AGE_RESTRICTED, True),
    (ErrorCode.VIDEO_PRIVATE, False), (ErrorCode.VIDEO_UNAVAILABLE, False),
])
async def test_resource_terminal_boundary(stack, tmp_path, audio, code, continues):
    worker, ytdlp = stack
    failure = AsyncMock(side_effect=DownloadError(code, PRIVATE_DETAIL))
    ytdlp._downloader.download = failure
    ytdlp._downloader.extract_transcript_only = failure
    last = candidate('cdp')
    worker.downloader_manager.downloaders.append(last)
    worker.settings.audio_download_priority = worker.settings.transcript_only_priority = 'ytdlp,cdp'
    args = (URL, VIDEO, tmp_path, audio, not audio)
    if continues:
        result = await worker.downloader_manager.download_with_fallback(*args)
        assert result.downloader == 'cdp'
        assert (result.audio_path if audio else result.transcript_path).is_file()
    else:
        with pytest.raises(AllDownloadersFailed) as exc:
            await worker.downloader_manager.download_with_fallback(*args)
        assert exc.value.error_code == code
        last.download_resources.assert_not_awaited()


@pytest.mark.asyncio
async def test_completed_result_ignores_legacy_list_details(stack, tmp_path):
    worker, _ = stack
    task = Task(id='legacy', video_id=VIDEO, video_url=URL, status=TaskStatus.PENDING)
    await worker.db.create_task(task)
    source = tmp_path / 'test.en.srt'
    source.write_bytes(b'fixture')
    transcript = await worker.file_service.create_file_record(VIDEO, FileType.TRANSCRIPT, source)
    await worker.db.update_task_completed(
        task.id, transcript_file_id=transcript.id, partial_success=True,
        failure_details='[{"error_code":"DOWNLOAD_FAILED"}]',
    )
    saved = await worker.db.get_task(task.id)
    polled = (await worker.task_service.get_task(task.id)).result
    pushed = (await worker.callback_service._build_payload(saved)).result
    assert polled == pushed
    assert polled.partial_success and polled.failure_details is None


@pytest.mark.asyncio
@pytest.mark.parametrize('phase', ['download', 'store', 'commit'])
async def test_transcript_fallback_exception_commits_original_failure(stack, webhook, monkeypatch, phase):
    worker, ytdlp = stack
    ytdlp._downloader.download = AsyncMock(side_effect=DownloadError(ErrorCode.NETWORK_ERROR, 'audio failed'))
    # Avoid the provider's local retry; drive the real Worker with its task retry already exhausted.
    monkeypatch.setattr(ytdlp, 'should_retry', lambda error: False)
    ytdlp._downloader._extract_info_only = Mock(return_value=_InfoExtractionResult(
        VideoInfo(title='Fixture'), VIDEO, raw_tracks(),
    ))
    ytdlp._downloader._tikhub_service.fetch_subtitle = AsyncMock(side_effect=write_caption)
    fault = AsyncMock(side_effect=OSError(PRIVATE_DETAIL))
    if phase == 'commit':
        monkeypatch.setattr(worker, '_update_task_completed_with_retry', fault)
    elif phase == 'store':
        monkeypatch.setattr(worker.file_service, 'create_file_record', fault)
    else:
        manager = worker.downloader_manager
        download = manager.download_with_fallback

        async def fail_caption_download(**kwargs):
            if not kwargs['include_audio']:
                return await fault()
            return await download(**kwargs)

        monkeypatch.setattr(manager, 'download_with_fallback', fail_caption_download)

    saved = await run_task(worker, transcript=False)
    fault.assert_awaited_once()
    assert saved.status == TaskStatus.FAILED and saved.error_code == ErrorCode.NETWORK_ERROR
    assert saved.audio_file_id is saved.transcript_file_id is None
    body = webhook.get_nowait()
    assert PRIVATE_DETAIL.encode() not in body
    wire = json.loads(body)
    assert wire['status'] == 'failed' and wire['error']['code'] == 'NETWORK_ERROR'
    worker.notify_service.notify_failed.assert_awaited_once()


@pytest.mark.asyncio
async def test_third_party_rate_limit_message_is_neutral(stack, webhook):
    worker, _ = stack
    manager = worker.downloader_manager

    async def deliver(*, output_dir, include_audio, include_transcript, **kwargs):
        transcript = output_dir / 'test.en.srt'
        transcript.write_bytes(b'fixture')
        return DownloaderResult(
            True, 'tikhub', VideoMetadata(VIDEO), None, transcript, True,
            subtitle_provenance=SubtitleProvenance('en', False, 'en', 'audio_language_match'),
            partial_success=True,
            audio_error_code=ErrorCode.RATE_LIMITED.value,
            failure_details={'audio': {
                'requested': True, 'success': False,
                'http_status_code': 403, 'error_code': ErrorCode.RATE_LIMITED.value,
            }},
        )

    third_party = Mock(
        supports_resource_download=True, is_available=True,
        download_resources=AsyncMock(side_effect=deliver),
        fetch_metadata=AsyncMock(return_value={'live_broadcast_content': 'none'}),
        should_retry=Mock(return_value=False),
    )
    third_party.name = 'tikhub'
    manager.downloaders = [third_party]
    worker.settings.audio_download_priority = worker.settings.transcript_only_priority = 'tikhub'
    saved = await run_task(worker)
    assert saved.status == TaskStatus.COMPLETED and saved.partial_success
    details = json.loads(saved.failure_details)
    assert details['audio']['error']['code'] == 'RATE_LIMITED'
    assert details['audio']['error']['message'] == 'Rate limited by upstream service'
    assert 'YouTube' not in saved.failure_details
    wire = await asyncio.wait_for(webhook.get(), timeout=2)
    assert 'YouTube' not in wire.decode()
    assert json.loads(wire)['result']['failure_details'] == details
    assert worker.ip_ban_breaker.get_current_level() == IPBanLevel.NORMAL
    worker.notify_service.send_ip_ban_notification.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('mode', ['retry', 'exhausted', 'full_ban', 'full_ban_allowed'])
async def test_audio_retry_precedes_subtitle_fallback(stack, webhook, tmp_path, monkeypatch, mode):
    worker, ytdlp = stack
    manager = worker.downloader_manager
    error = DownloadError(ErrorCode.DOWNLOAD_FAILED, PRIVATE_DETAIL)
    ytdlp._downloader.download = AsyncMock(side_effect=error)
    source = tmp_path / 'test.en.srt'
    source.write_bytes(b'fixture')
    if mode in {'retry', 'exhausted'}:
        cached = await worker.file_service.create_file_record(VIDEO, FileType.TRANSCRIPT, source, upload_source='manual')
        monkeypatch.setitem(RETRY_CONFIG, error.error_code, {'max_retries': 1, 'backoff': [0], 'jitter': 0})
        saved = await run_task(worker, transcript=False, retries=int(mode == 'exhausted'))
        if mode == 'retry':
            assert saved.status == TaskStatus.PENDING and saved.retry_count == 1
            assert saved.audio_file_id is saved.transcript_file_id is None
            priority, sequence, task_id = await asyncio.wait_for(worker.task_service.task_queue.get(), 2)
            assert (priority, task_id) == (RETRY_QUEUE_PRIORITY, saved.id)
            assert sequence == 1
            assert webhook.empty()
        else:
            assert saved.status == TaskStatus.COMPLETED and saved.reused_transcript
            assert saved.transcript_file_id == cached.id and saved.audio_file_id is None
            assert saved.partial_success
            assert json.loads(webhook.get_nowait())['result']['partial_success'] is True
    else:
        ytdlp._downloader._extract_info_only = Mock(return_value=_InfoExtractionResult(
            VideoInfo(title='Fixture'), VIDEO, raw_tracks(),
        ))
        ytdlp._downloader._tikhub_service.fetch_subtitle = AsyncMock(side_effect=write_caption)
        await worker.ip_ban_breaker.trigger_full_ban()
        allowed = mode == 'full_ban_allowed'
        if allowed:
            worker.ip_ban_breaker.banned_at -= timedelta(
                seconds=worker.settings.ip_ban_min_wait_before_retry + 1,
            )
        task = Task(id='blocked', video_id=VIDEO, video_url=URL, include_audio=True,
                    include_transcript=False, status=TaskStatus.DOWNLOADING, retry_count=1)
        await worker.db.create_task(task)
        with pytest.raises(AllDownloadersFailed) as exc:
            await manager.download_with_fallback(URL, VIDEO, tmp_path, True, False)
        # 透过真实编排计数：若未放行，连字幕链的元数据前置请求也不得启动。
        manager.download_with_fallback = AsyncMock(wraps=manager.download_with_fallback)
        await worker._handle_download_error(task, exc.value)
        saved = await worker.db.get_task(task.id)
        assert manager.download_with_fallback.await_count == int(allowed)
        assert ytdlp._downloader._extract_info_only.call_count == int(allowed)
        assert saved.status == (TaskStatus.COMPLETED if allowed else TaskStatus.FAILED)
        assert saved.partial_success is allowed
        assert worker.ip_ban_breaker.get_current_level() == (
            IPBanLevel.AUDIO_BANNED if allowed else IPBanLevel.FULLY_BANNED
        )
