"""#51：在 HTTP 边界对照 TikHub web_v2 契约，保留 worker/SQLite 字幕三态回归。"""

import asyncio
import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
import pytest_asyncio

from src.config import Settings
from src.core.downloader import YouTubeDownloader
from src.core.worker import DownloadWorker
from src.db.models import ErrorCode, FileType, Task, TaskPriority, TaskStatus
from src.downloaders.exceptions import AllDownloadersFailed, DownloaderError
from src.downloaders.manager import DownloaderManager
from src.downloaders.tikhub_downloader import TikHubDownloader
from src.utils.logger import logger as app_logger
from src.services.file_service import FileService
from src.services.task_service import TaskService
from src.services.tikhub_service import TikHubError, TikHubService, fetch_caption_content

TEST_VIDEO_ID = "dQw4w9WgXcQ"
TEST_VIDEO_URL = f"https://www.youtube.com/watch?v={TEST_VIDEO_ID}"
AUDIO_URL = "https://rr3---sn-test.googlevideo.com/videoplayback?id=test&ip=203.0.113.9"
AUDIO_CONTENT = b"\x00\x00\x00\x20ftypM4A fake-audio-payload"
# 生产实测同步响应结构：data 是对象，SRT 位于 data.content（见 fixture）
SYNC_CAPTIONS_FIXTURE = json.loads(
    (Path(__file__).parent.parent / "fixtures" / "tikhub_web_v2_captions_sync.json").read_text(
        encoding="utf-8"
    )
)
SRT_CONTENT = SYNC_CAPTIONS_FIXTURE["data"]["content"]
JOB_ID = "123e4567-e89b-12d3-a456-426614174000"
WEB_V2 = "/api/v1/youtube/web_v2"


@dataclass
class FakeTikHubAPI:
    """https://api.tikhub.io/openapi.json: ResponseModel 包装四个 web_v2 端点。

    同步 get_video_captions 生产实测返回对象（video_id/language_code/language_name/format/content，
    见 tests/fixtures/tikhub_web_v2_captions_sync.json）；异步路径为 processing/job_id +
    queued/active/completed，完成的 SRT 亦位于 data.content；streams_v2 的 URL 已解密。
    """

    subtitle_status: int = 200
    directory_status: int = 200
    invalid_directory_json: bool = False
    title: str = "This Fixture Video"
    description: str = "fixture"
    directory: dict = field(default_factory=lambda: {
        "video_id": TEST_VIDEO_ID,
        "captions": [{"language_code": "en", "language_name": "English", "is_auto": False}],
    })
    streams: dict = field(default_factory=lambda: {
        "adaptive_formats": [{"itag": 140, "url": AUDIO_URL, "has_signature": False}],
        "formats": [{"itag": 18, "mime_type": "video/mp4", "url": AUDIO_URL + "&video=1"}],
    })
    job_payload: dict | None = None
    poll_states: list[str] = field(default_factory=list)
    requests: list[tuple[str, dict[str, str]]] = field(default_factory=list)
    audio_requests: list[httpx.Request] = field(default_factory=list)
    expected_audio_url: str = AUDIO_URL
    audio_content: bytes = AUDIO_CONTENT

    def params_for(self, endpoint: str) -> list[dict[str, str]]:
        return [params for path, params in self.requests if path == f"{WEB_V2}/{endpoint}"]

    def handle(self, request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        if str(request.url) == self.expected_audio_url:
            self.audio_requests.append(request)
            return httpx.Response(200, content=self.audio_content)
        assert request.url.host == "api.tikhub.io"
        assert request.headers["Authorization"] == "Bearer tikhub-test-key"
        assert request.headers["accept"] == "application/json"
        path = request.url.path
        params = dict(request.url.params)
        self.requests.append((path, params))
        assert len(params) == len(request.url.params.multi_items())
        if path == f"{WEB_V2}/get_video_captions_result":
            assert params == {"job_id": JOB_ID, "format": "srt"}
            status = self.poll_states.pop(0) if self.poll_states else "queued"
            payload = {"job_id": JOB_ID, "status": status}
            if status == "completed":
                payload.update(language_code="en", language_name="English", format="srt",
                               content=SRT_CONTENT, available_languages=["en", "ja"])
            return httpx.Response(200, json={"code": 200, "data": payload})
        video_id = params["video_id"]
        assert video_id in (TEST_VIDEO_ID, "anotherVideo")
        if path == f"{WEB_V2}/get_video_info_v2":
            assert params == {"video_id": video_id, "need_format": "true"}
            payload = {"title": self.title, "author": "Fixture Channel", "channel_id": "UC123",
                       "length_seconds": 12, "description": self.description, "view_count": 42,
                       "upload_date": "2026-12-02", "thumbnail_url": "https://i.ytimg.com/fixture.jpg",
                       "captions": [], "live_status": "is_live"}
        elif path == f"{WEB_V2}/get_video_streams_v2":
            assert params == {"video_id": video_id}
            payload = self.streams
        elif path == f"{WEB_V2}/get_video_captions" and "language_code" not in params:
            assert params == {"video_id": video_id}
            if self.directory_status != 200:
                return httpx.Response(self.directory_status)
            if self.invalid_directory_json:
                return httpx.Response(200, text="not JSON")
            payload = self.directory
        else:
            assert path == f"{WEB_V2}/get_video_captions", request.url
            assert params["language_code"] in ("en", "zh-Hans", "zh-CN", "zh-TW", "a.en", "a.zh")
            assert params == {"video_id": video_id, "language_code": params["language_code"], "format": "srt"}
            if self.subtitle_status != 200:
                return httpx.Response(self.subtitle_status)
            payload = self.job_payload if self.job_payload is not None else SYNC_CAPTIONS_FIXTURE["data"]
        return httpx.Response(200, json={"code": 200, "data": payload})

    @property
    def probes(self) -> list[dict[str, str]]:
        return [p for p in self.params_for("get_video_captions") if "language_code" not in p]

    @property
    def subtitle_requests(self) -> list[dict[str, str]]:
        return [p for p in self.params_for("get_video_captions") if "language_code" in p]


@dataclass
class TikHubStack:
    settings: Settings
    db: object
    tmp: Path
    fake: FakeTikHubAPI
    manager: DownloaderManager


@pytest_asyncio.fixture
async def stack(test_db, tmp_path):
    settings = Settings(
        api_key="test-api-key", wecom_webhook_url="", tikhub_api_key="tikhub-test-key",
        metadata_priority="tikhub", transcript_only_priority="tikhub", audio_download_priority="tikhub",
        downloader_priority="tikhub", data_dir=tmp_path, file_retention_days=1, dry_run=False,
    )
    fake = FakeTikHubAPI()
    manager = DownloaderManager(settings, test_db)
    assert [d.name for d in manager.downloaders] == ["tikhub"]
    tikhub = manager.downloaders[0]
    await tikhub.client.aclose()
    tikhub.client = httpx.AsyncClient(transport=httpx.MockTransport(fake.handle))
    try:
        yield TikHubStack(settings, test_db, tmp_path, fake, manager)
    finally:
        await manager.close()


def _make_worker(stack: TikHubStack) -> DownloadWorker:
    files = FileService(stack.db, stack.settings)
    task_service = TaskService(stack.db, stack.settings, files)
    worker = DownloadWorker(
        db=stack.db, settings=stack.settings, task_service=task_service,
        file_service=files, callback_service=MagicMock(),
        notify_service=AsyncMock(), downloader_manager=stack.manager, metrics_collector=None,
    )
    worker._check_ip_ban_and_decide = AsyncMock(return_value=None)
    return worker


async def _run_task(stack, worker, include_audio, include_transcript, task_id):
    task = Task(
        id=task_id, video_id=TEST_VIDEO_ID, video_url=TEST_VIDEO_URL,
        status=TaskStatus.PENDING, include_audio=include_audio, include_transcript=include_transcript,
        priority=TaskPriority.NORMAL, created_at=datetime.now(timezone.utc), retry_count=0,
    )
    await stack.db.create_task(task)
    await worker.task_service.requeue_task(task.id)
    worker._running = True
    with patch("src.core.worker.asyncio.sleep", new_callable=AsyncMock):
        await worker._process_next_task()
    final_task = await stack.db.get_task(task.id)
    assert final_task is not None
    return final_task


async def _files_for(stack: TikHubStack) -> dict:
    return await FileService(stack.db, stack.settings).get_all_files_for_video(TEST_VIDEO_ID)


def _assert_audio_bytes(stack: TikHubStack, files: dict) -> None:
    audio_record = files["audio"]
    assert audio_record is not None
    assert (stack.settings.data_dir / audio_record.filepath).read_bytes() == stack.fake.audio_content


@pytest.mark.asyncio
@pytest.mark.parametrize("case, expected", [
    ("single", "single_audio_stream"),
    ("original-query", "original_audio_locked"),
    ("original-xtags", "original_audio_locked"),
    ("original-sibling", "original_audio_locked"),
    ("missing-url", None),
    ("unsupported-mime", None),
    ("two-unmarked", None),
])
async def test_tikhub_audio_proof_controls_second_worker_request(stack, case, expected):
    streams = json.loads((Path(__file__).parents[1] / "fixtures/youtube_single_track_audio_formats.json").read_text())
    selected = streams[1]
    if case == "original-sibling":
        selected = streams[-1] | {"audioTrack": {"id": "zh.main"}}
        streams = [
            streams[1] | {"audioTrack": {"id": "en.main"}},
            {"audio_track": {"id": "zh.main", "isOriginal": True}, "signatureCipher": "opaque"},
            selected,
        ]
    elif case.startswith("original-"):
        tag = ("ACONT=ORIGINAL&LANG=zh-Hans" if case == "original-query" else
               "xtags=acont%3Doriginal%3Alang%3Dzh-Hans")
        selected = {**streams[-1], "url": AUDIO_URL + "&" + tag}
        streams = [{**streams[1], "url": AUDIO_URL + "&acont=dubbed-auto&lang=en"}, selected]
    elif case != "single":
        selected = {**selected, "audioTrack": {"id": "en.secondary"}}
        if case == "missing-url":
            other = {"audio_track": {"id": "zh.main"}, "signatureCipher": "opaque"}
        elif case == "unsupported-mime":
            other = {"mime_type": "audio/ogg", "url": AUDIO_URL + "&other=1", "language": "zh"}
        else:
            other = {**streams[-1], "audioTrack": {"id": "en.alternate"}}
        streams = [selected, other]
    stack.fake.expected_audio_url = selected["url"]
    if selected["ext"] == "webm":
        stack.fake.audio_content = b"\x1a\x45\xdf\xa3 fixture WebM"
    stack.fake.streams["adaptive_formats"] = streams
    stack.fake.streams["formats"][0]["audioTrack"] = {"id": "video-only"}
    worker = _make_worker(stack)
    first = await _run_task(stack, worker, True, False, "first")
    second = await _run_task(stack, worker, True, False, "second")
    assert first.status == second.status == TaskStatus.COMPLETED
    old = await stack.db.get_file(first.audio_file_id)
    active = await stack.db.get_file_by_video(TEST_VIDEO_ID, FileType.AUDIO)
    assert (active.id, active.decision_reason) == (second.audio_file_id, expected)
    assert old.decision_reason == expected
    assert old.format == active.format == selected["ext"]
    assert second.reused_audio is (expected is not None)
    assert old.is_superseded is (expected is None)
    assert (first.audio_file_id == second.audio_file_id) is (expected is not None)
    assert [str(request.url) for request in stack.fake.audio_requests] == [selected["url"]] * (1 if expected else 2)
    _assert_audio_bytes(stack, {"audio": old})
    _assert_audio_bytes(stack, {"audio": active})


@pytest.mark.asyncio
async def test_tikhub_missing_original_url_does_not_download_dub(stack):
    stack.fake.streams["adaptive_formats"] = [
        {"itag": 140, "audioTrack": {"id": "zh.4"}},
        {"itag": 140, "url": AUDIO_URL + "&xtags=acont=dubbed-auto:lang=en"},
    ]
    with pytest.raises(DownloaderError, match="No original audio URL available"):
        await stack.manager.downloaders[0].download_resources(
            TEST_VIDEO_URL, TEST_VIDEO_ID, stack.tmp, include_transcript=False,
        )
    assert stack.fake.audio_requests == []


@pytest.mark.asyncio
@pytest.mark.parametrize("original", [
    {"audio_track": {"id": "zh.main", "isOriginal": True}, "signatureCipher": "opaque"},
    {"audioTrack": {"id": "zh.4"}, "mime_type": "audio/ogg", "url": AUDIO_URL + "&other=1"},
])
async def test_tikhub_refuses_unverified_alternate_when_original_is_unavailable(stack, original):
    stack.fake.streams["adaptive_formats"] = [
        original, {"itag": 140, "url": AUDIO_URL, "audioTrack": {"id": "en.main"}},
    ]
    downloader = stack.manager.downloaders[0]
    with pytest.raises(TikHubError, match="No original audio URL available"):
        await downloader._select_audio_url(TEST_VIDEO_ID)
    assert stack.fake.params_for("get_video_streams_v2") == [{"video_id": TEST_VIDEO_ID}]
    assert stack.fake.audio_requests == []


@pytest.mark.asyncio
@pytest.mark.parametrize("original", [
    {"itag": 251, "isOriginal": True, "signatureCipher": "opaque"},
    {"audioQuality": "AUDIO_QUALITY_MEDIUM", "url": AUDIO_URL + "&acont=original"},
    {"acodec": "opus", "isOriginal": True},
    {"audioChannels": 2, "audio_track_type": "ORIGINAL", "original": True},
])
async def test_tikhub_catalog_keeps_originals_without_audio_markers(stack, original):
    stack.fake.streams["adaptive_formats"] = [
        original, {"itag": 140, "url": AUDIO_URL, "audioTrack": {"id": "en.main"}},
    ]
    downloader = stack.manager.downloaders[0]
    with pytest.raises(TikHubError, match="No original audio URL available"):
        await downloader._select_audio_url(TEST_VIDEO_ID)
    assert stack.fake.params_for("get_video_streams_v2") == [{"video_id": TEST_VIDEO_ID}]
    assert stack.fake.audio_requests == []


@pytest.mark.asyncio
@pytest.mark.parametrize("manifest_url", [
    "https://manifest.googlevideo.com/api/audio/media?id=audio.m3u8", "https://manifest.googlevideo.com/a.mpd",
])
async def test_tikhub_prefers_direct_encoding_of_manifest_original(stack, manifest_url):
    stack.fake.streams["adaptive_formats"] = [
        {"itag": 140, "mime_type": "audio/mp4; codecs=\"mp4a.40.2\"", "audioTrack": {"id": "zh.main"},
         "url": manifest_url, "protocol": "m3u8_native"},
        {"itag": 140, "mime_type": "audio/mp4; codecs=\"mp4a.40.2\"", "audioTrack": {"id": "zh.main"},
         "url": AUDIO_URL, "audioIsDefault": True},
        {"itag": 140, "url": AUDIO_URL + "&alternate=1", "audioTrack": {"id": "en.main"}},
    ]
    downloader = stack.manager.downloaders[0]
    assert await downloader._select_audio_url(TEST_VIDEO_ID) == (AUDIO_URL, "m4a", "original_audio_locked")
    assert stack.fake.audio_requests == []


@pytest.mark.asyncio
async def test_tikhub_refuses_manifest_only_original(stack):
    stack.fake.streams["adaptive_formats"] = [
        {"itag": 140, "mime_type": "audio/mp4", "audioTrack": {"id": "zh.main"}, "isOriginal": True,
         "url": "https://manifest.googlevideo.com/api/audio/media?id=audio.m3u8", "protocol": "m3u8_native"},
        {"itag": 140, "url": AUDIO_URL, "audioTrack": {"id": "en.main"}},
    ]
    downloader = stack.manager.downloaders[0]
    with pytest.raises(TikHubError, match="No original audio URL available"):
        await downloader._select_audio_url(TEST_VIDEO_ID)
    assert stack.fake.audio_requests == []


@pytest.fixture
def loguru_messages():
    messages = []
    sink = app_logger.add(lambda m: messages.append(m.record["message"]), level="ERROR")
    yield messages
    app_logger.remove(sink)


@pytest.mark.asyncio
class TestIndependentCapabilityCache:
    @pytest.mark.parametrize("first", ["transcript", "audio"])
    async def test_metadata_cache_does_not_replace_other_capabilities(self, stack, first):
        worker = _make_worker(stack)
        want_audio = first == "audio"
        result = await _run_task(stack, worker, want_audio, not want_audio, "first")
        assert result.status == TaskStatus.COMPLETED
        assert len(stack.fake.params_for("get_video_info_v2")) == 1
        assert len(stack.fake.params_for("get_video_streams_v2")) == int(want_audio)
        assert len(stack.fake.probes) == len(stack.fake.subtitle_requests) == int(not want_audio)
        files = await _files_for(stack)
        if want_audio:
            _assert_audio_bytes(stack, files)
            assert files["transcript"] is None
        else:
            assert files["transcript"] is not None
            assert files["audio"] is None

        result = await _run_task(stack, worker, not want_audio, want_audio, "second")
        assert result.status == TaskStatus.COMPLETED
        assert len(stack.fake.params_for("get_video_info_v2")) == 1
        assert len(stack.fake.params_for("get_video_streams_v2")) == 1
        assert len(stack.fake.probes) == len(stack.fake.subtitle_requests) == 1
        files = await _files_for(stack)
        _assert_audio_bytes(stack, files)
        assert files["transcript"] is not None

    async def test_incomplete_directory_is_refetched_after_upstream_recovers(self, stack):
        downloader = stack.manager.downloaders[0]
        args = (TEST_VIDEO_URL, TEST_VIDEO_ID, stack.tmp, False, True)
        directory = stack.fake.directory
        stack.fake.directory = {"status": "processing", "job_id": JOB_ID, "captions": []}
        with pytest.raises(DownloaderError, match="status='processing'"):
            await downloader.download_resources(*args)
        assert stack.fake.subtitle_requests == []
        stack.fake.directory = directory
        result = await downloader.download_resources(*args)
        assert stack.fake.probes == [{"video_id": TEST_VIDEO_ID}] * 2
        assert len(stack.fake.params_for("get_video_info_v2")) == 1
        assert result.has_transcript is True
        assert result.transcript_path.suffix == ".srt"
        assert result.transcript_path.read_text(encoding="utf-8") == SRT_CONTENT

    @pytest.mark.parametrize("transcripts", [False, True])
    async def test_repeated_downloads_reuse_only_the_requested_capabilities(self, stack, transcripts):
        out1 = stack.tmp / "out1"
        out1.mkdir()
        result1 = await stack.manager.download_with_fallback(
            TEST_VIDEO_URL, TEST_VIDEO_ID, out1, True, transcripts
        )
        assert result1.audio_path is not None
        assert bool(result1.transcript_path) is transcripts
        requests = list(stack.fake.requests)
        assert len(requests) == (4 if transcripts else 2)
        out2 = stack.tmp / "out2"
        out2.mkdir()
        result2 = await stack.manager.download_with_fallback(
            TEST_VIDEO_URL, TEST_VIDEO_ID, out2, not transcripts, transcripts
        )
        assert stack.fake.requests == requests
        if transcripts:
            assert result2.has_transcript is True
            assert result2.transcript_path != result1.transcript_path
            assert result2.transcript_path.read_text(encoding="utf-8") == SRT_CONTENT
        else:
            assert result2.audio_path.read_bytes() == AUDIO_CONTENT

    async def test_late_metadata_response_does_not_replace_resource_cache(self, stack):
        downloader = stack.manager.downloaders[0]
        metadata_requested = asyncio.Event()
        release_metadata = asyncio.Event()

        async def hold_first_metadata(request):
            response = stack.fake.handle(request)
            if request.url.path == f"{WEB_V2}/get_video_info_v2" and not metadata_requested.is_set():
                metadata_requested.set()
                await release_metadata.wait()
            return response

        async with httpx.AsyncClient(transport=httpx.MockTransport(hold_first_metadata)) as client:
            with patch.object(downloader, "client", client):
                async with asyncio.timeout(5), asyncio.TaskGroup() as race:
                    metadata = race.create_task(downloader.fetch_metadata(TEST_VIDEO_URL, TEST_VIDEO_ID))
                    await metadata_requested.wait()
                    await downloader.download_resources(TEST_VIDEO_URL, TEST_VIDEO_ID, stack.tmp / "full", True, True)
                    release_metadata.set()
                assert metadata.result() is not None
                requests = list(stack.fake.requests)
                reused = await downloader.download_resources(
                    TEST_VIDEO_URL, TEST_VIDEO_ID, stack.tmp / "reuse", True, True
                )
        assert len(requests) == 5  # 两次并发 metadata，其余三种能力各一次
        assert stack.fake.requests == requests
        assert reused.audio_path.read_bytes() == AUDIO_CONTENT
        assert reused.transcript_path.read_text(encoding="utf-8") == SRT_CONTENT

    async def test_content_cache_is_keyed_by_video_and_language(self, stack):
        downloader = stack.manager.downloaders[0]
        for video_id, code in [(TEST_VIDEO_ID, "en"), (TEST_VIDEO_ID, "zh-Hans"),
                               (TEST_VIDEO_ID, "en"), ("anotherVideo", "en")]:
            path = await downloader._download_subtitle(code, stack.tmp, video_id)
            assert path.name == f"{video_id}.{code}.srt"
            assert path.read_text(encoding="utf-8") == SRT_CONTENT
        assert [(p["video_id"], p["language_code"]) for p in stack.fake.subtitle_requests] == [
            (TEST_VIDEO_ID, "en"), (TEST_VIDEO_ID, "zh-Hans"), ("anotherVideo", "en"),
        ]

    @pytest.mark.parametrize("stream", [{"itag": "140"}, {"mime_type": 'audio/mp4; codecs="mp4a.40.2"'}])
    async def test_audio_selection_accepts_string_itag_and_mime_type(self, stack, stream):
        stack.fake.streams["adaptive_formats"] = [{"itag": 140, "url": None}]
        stack.fake.streams["formats"].append({**stream, "url": AUDIO_URL})
        result = await stack.manager.downloaders[0].download_resources(
            TEST_VIDEO_URL, TEST_VIDEO_ID, stack.tmp, True, False
        )
        assert len(stack.fake.params_for("get_video_streams_v2")) == 1
        assert result.audio_path.read_bytes() == AUDIO_CONTENT


@pytest.mark.asyncio
class TestTranscriptTristateThroughWorker:
    async def test_subtitle_fetch_503_keeps_unknown_state_and_delivers_audio(self, stack, loguru_messages):
        stack.fake.subtitle_status = 503
        final = await _run_task(stack, _make_worker(stack), True, True, "t-503")
        assert final.status == TaskStatus.COMPLETED
        assert len(stack.fake.subtitle_requests) == 1
        resource = await stack.db.get_video_resource(TEST_VIDEO_ID)
        assert resource is not None and resource.has_native_transcript is None
        files = await _files_for(stack)
        _assert_audio_bytes(stack, files)
        assert files["transcript"] is None
        assert any("[TIKHUB_WEB_V2] Subtitle request failed" in msg and "503" in msg for msg in loguru_messages)
        result = await stack.manager.download_with_fallback(
            TEST_VIDEO_URL, TEST_VIDEO_ID, stack.tmp / "mixed-result", True, True
        )
        assert result.partial_success is True
        assert result.has_transcript is None
        assert "503" in result.transcript_error
        assert len(stack.fake.probes) == 1  # 目录成功可复用；内容失败不得缓存
        assert len(stack.fake.subtitle_requests) == 2

    @pytest.mark.parametrize(("override", "error", "reason"), [
        ({}, None, "captions missing or not a list"),
        ({"captions": {}}, None, "captions missing or not a list"),
        ({"status": "processing", "job_id": JOB_ID}, None, "status='processing'"),
        ({"captions": [{"language_name": "English"}]}, None, "invalid caption language_code"),
        ({"captions": [{"language_code": "../en"}]}, None, "invalid caption language_code"),
        ({}, "http", "503"),
        ({}, "json", "invalid JSON"),
    ], ids=["missing", "not-list", "processing", "missing-language", "invalid-language", "http", "json"])
    async def test_incomplete_subtitle_directory_keeps_unknown_and_delivers_audio(
        self, stack, loguru_messages, override, error, reason
    ):
        stack.fake.directory = override
        stack.fake.directory_status = 503 if error == "http" else 200
        stack.fake.invalid_directory_json = error == "json"
        final = await _run_task(stack, _make_worker(stack), True, True, "t-incomplete")
        assert final.status == TaskStatus.COMPLETED
        resource = await stack.db.get_video_resource(TEST_VIDEO_ID)
        assert resource is not None and resource.has_native_transcript is None
        files = await _files_for(stack)
        _assert_audio_bytes(stack, files)
        assert files["transcript"] is None
        assert stack.fake.subtitle_requests == []
        assert stack.fake.probes == [{"video_id": TEST_VIDEO_ID}]
        assert any("[TIKHUB_WEB_V2]" in msg and reason in msg for msg in loguru_messages)

    async def test_non_object_subtitle_entry_keeps_unknown_and_delivers_audio(self, stack, loguru_messages):
        stack.fake.directory = {"captions": [None]}
        final = await _run_task(stack, _make_worker(stack), True, True, "t-null-entry")
        assert final.status == TaskStatus.COMPLETED
        resource = await stack.db.get_video_resource(TEST_VIDEO_ID)
        assert resource is not None and resource.has_native_transcript is None
        files = await _files_for(stack)
        _assert_audio_bytes(stack, files)
        assert files["transcript"] is None
        assert stack.fake.subtitle_requests == []
        reason = "Subtitle directory probe incomplete: captions contains a non-object entry"
        assert any(reason in msg for msg in loguru_messages)
        with pytest.raises(DownloaderError) as failed:
            await stack.manager.downloaders[0].download_resources(TEST_VIDEO_URL, TEST_VIDEO_ID, stack.tmp, False, True)
        assert failed.value.message == reason
        assert failed.value.error_code == ErrorCode.DOWNLOAD_FAILED
        assert stack.fake.probes == [{"video_id": TEST_VIDEO_ID}] * 2

    async def test_empty_subtitle_list_confirms_absent(self, stack):
        stack.fake.directory = {"captions": [], "message": "No transcript is available for this video"}
        final = await _run_task(stack, _make_worker(stack), True, True, "t-empty")
        assert final.status == TaskStatus.COMPLETED
        assert stack.fake.subtitle_requests == []
        resource = await stack.db.get_video_resource(TEST_VIDEO_ID)
        assert resource is not None and resource.has_native_transcript is False
        files = await _files_for(stack)
        _assert_audio_bytes(stack, files)
        assert files["transcript"] is None
        result = await stack.manager.downloaders[0].download_resources(TEST_VIDEO_URL, TEST_VIDEO_ID, stack.tmp, False, True)
        assert result.has_transcript is False
        assert len(stack.fake.probes) == 1

    @pytest.mark.parametrize("language", ["zh-Hans", "zh-CN", "zh-TW"])
    async def test_subtitle_200_confirms_present_and_writes_file(self, stack, language):
        stack.fake.directory["captions"].extend([
            {"language_code": "a.en"}, {"language_code": language, "is_auto": False},
        ])
        await stack.manager._save_metadata_to_db(TEST_VIDEO_ID, {
            "title": "An English title", "audio_language": "cmn", "live_broadcast_content": "none",
        })
        worker = _make_worker(stack)
        old_path = stack.tmp / "old.srt"
        old_path.write_text("old transcript", encoding="utf-8")
        old = await worker.file_service.create_file_record(TEST_VIDEO_ID, FileType.TRANSCRIPT, old_path,
                                                           language=language)
        await stack.db.create_task(Task(id="old-task", video_id=TEST_VIDEO_ID, video_url=TEST_VIDEO_URL,
                                        status=TaskStatus.COMPLETED, transcript_file_id=old.id))
        final = await _run_task(stack, worker, True, True, "t-200")
        assert final.transcript_file_id and final.transcript_file_id != old.id
        assert not final.reused_transcript
        historical = await stack.db.get_task("old-task")
        assert historical.transcript_file_id == old.id
        historical_file, historical_path = await worker.file_service.get_file(historical.transcript_file_id)
        assert historical_file.filepath == old.filepath and historical_file.decision_reason is None
        assert historical_path.read_text(encoding="utf-8") == "old transcript"
        assert final.status == TaskStatus.COMPLETED
        resource = await stack.db.get_video_resource(TEST_VIDEO_ID)
        assert resource is not None and resource.has_native_transcript is True
        files = await _files_for(stack)
        assert files["transcript"].id == final.transcript_file_id
        transcript_path = stack.settings.data_dir / files["transcript"].filepath
        assert transcript_path.exists()
        assert transcript_path.read_text(encoding="utf-8") == SRT_CONTENT
        _assert_audio_bytes(stack, files)
        assert stack.fake.subtitle_requests == [{"video_id": TEST_VIDEO_ID, "language_code": language, "format": "srt"}]
        response = (await worker.task_service.get_task(final.id)).model_dump(mode="json")
        assert response["video_info"]["audio_language"] == "cmn"
        transcript = response["files"]["transcript"]
        assert {key: transcript[key] for key in ("language", "is_auto", "audio_language", "decision_reason")} == {
            "language": language, "is_auto": False, "audio_language": "cmn", "decision_reason": "audio_language_match",
        }
        assert response["result"]["has_transcript"] is True
        assert response["result"]["audio_fallback"] is False

    async def test_english_title_is_not_overridden_by_chinese_description(self, stack):
        # Description is intentionally unread; a localized blurb must not relabel the title.
        # Both tracks are explicitly manual: title evidence never admits unmarked or automatic ones.
        stack.fake.title = "How the ocean works"
        stack.fake.description = "海洋科普中文介绍"
        manual = {"is_auto": False}
        stack.fake.directory = {"captions": [{"language_code": "zh", **manual}, {"language_code": "en", **manual}]}
        downloader = stack.manager.downloaders[0]
        result = await downloader.download_resources(TEST_VIDEO_URL, TEST_VIDEO_ID, stack.tmp, False, True)
        assert result.has_transcript is True and result.subtitle_provenance.language == "en"
        assert [request["language_code"] for request in stack.fake.subtitle_requests] == ["en"]

    async def test_rejected_subtitle_falls_back_to_audio_without_confirming_absence(self, stack):
        await stack.manager._save_metadata_to_db(TEST_VIDEO_ID, {
            "title": "普通话访谈", "audio_language": "zh-CN", "live_broadcast_content": "none",
        })
        stack.fake.directory = {"captions": [
            {"language_code": "en-orig"},
            {"language_code": "zh-Hans", "base_url": "https://example.test/?lang=en&TLaNg=zh-Hans"},
        ]}
        worker = _make_worker(stack)
        final = await _run_task(stack, worker, False, True, "fallback")
        assert final.audio_file_id and final.transcript_file_id is None
        response = (await worker.task_service.get_task(final.id)).model_dump(mode="json")
        assert response["result"]["has_transcript"] is False
        assert response["result"]["audio_fallback"] is True
        assert response["files"]["transcript"] is None
        assert stack.fake.subtitle_requests == []
        _assert_audio_bytes(stack, await _files_for(stack))
        # The catalog exists and was refused by policy: absence must stay unconfirmed.
        resource = await stack.db.get_video_resource(TEST_VIDEO_ID)
        assert resource is not None and resource.has_native_transcript is None
        result = await stack.manager.downloaders[0].download_resources(
            TEST_VIDEO_URL, TEST_VIDEO_ID, stack.tmp / "rejected", False, True,
        )
        assert (result.has_transcript, result.transcript_rejected_by_policy) == (False, True)
        assert result.transcript_path is None

    @pytest.mark.parametrize(("audio_language", "policy", "flags", "admitted", "is_auto"), [
        # Unknown origin is never manual: title fallback and manual_only both refuse it.
        (None, "original_only", {}, False, None),
        (None, "manual_only", {}, False, None),
        ("en", "manual_only", {}, False, None),
        # Independent audio language under original_only keeps unknown origin as unknown.
        ("en", "original_only", {}, True, None),
        # Explicit manual evidence is admitted everywhere.
        (None, "original_only", {"is_auto": False}, True, False),
        (None, "manual_only", {"isAuto": False}, True, False),
        ("en", "manual_only", {"is_auto_generated": False}, True, False),
        (None, "original_only", {"kind": "MANUAL"}, True, False),
        # An automatic marker wins over a contradictory manual-looking flag.
        ("en", "original_only", {"kind": "asr", "is_auto": False}, True, True),
    ])
    async def test_unmarked_caption_is_not_treated_as_manual(
        self, stack, audio_language, policy, flags, admitted, is_auto,
    ):
        stack.settings.subtitle_policy = policy
        # The manager hands the cached independent audio language to the downloader.
        await stack.manager._save_metadata_to_db(TEST_VIDEO_ID, {
            "title": "This Fixture Video", "audio_language": audio_language, "live_broadcast_content": "none",
        })
        stack.fake.directory = {"captions": [{"language_code": "en", "language_name": "English", **flags}]}
        result = await stack.manager.download_with_fallback(
            TEST_VIDEO_URL, TEST_VIDEO_ID, stack.tmp, False, True,
        )
        assert (result.has_transcript, result.transcript_rejected_by_policy) == (admitted, not admitted)
        assert bool(stack.fake.subtitle_requests) is admitted
        if admitted:
            assert result.subtitle_provenance.is_auto is is_auto

    @pytest.mark.parametrize(("flags", "stored"), [({}, None), ({"is_auto": True}, True), ({"is_auto": False}, False)])
    async def test_caption_origin_is_stored_without_inventing_auto(self, stack, flags, stored):
        await stack.manager._save_metadata_to_db(TEST_VIDEO_ID, {
            "title": "This Fixture Video", "audio_language": "en", "live_broadcast_content": "none",
        })
        stack.fake.directory = {"captions": [{"language_code": "en", "language_name": "English", **flags}]}
        worker = _make_worker(stack)
        final = await _run_task(stack, worker, True, True, f"origin-{stored}")
        assert final.status == TaskStatus.COMPLETED and final.transcript_file_id
        assert (await _files_for(stack))["transcript"].is_auto is stored
        transcript = (await worker.task_service.get_task(final.id)).model_dump(mode="json")["files"]["transcript"]
        assert transcript["language"] == "en" and transcript["decision_reason"] == "audio_language_match"
        if stored is None:
            assert "is_auto" not in transcript
        else:
            assert transcript["is_auto"] is stored

    async def test_policy_rejection_clears_stale_native_absence(self, stack):
        await stack.manager._save_metadata_to_db(TEST_VIDEO_ID, {
            "title": "普通话访谈", "audio_language": "zh-CN", "live_broadcast_content": "none",
        })
        await stack.db.execute(
            "UPDATE video_resources SET has_native_transcript = 0 WHERE video_id = ?", (TEST_VIDEO_ID,),
        )
        before = await stack.db.get_video_resource(TEST_VIDEO_ID)
        assert before is not None and before.has_native_transcript is False
        stack.fake.directory = {"captions": [
            {"language_code": "en-orig"},
            {"language_code": "zh-Hans", "base_url": "https://example.test/?lang=en&TLaNg=zh-Hans"},
        ]}
        final = await _run_task(stack, _make_worker(stack), False, True, "clear-stale")
        assert final.status == TaskStatus.COMPLETED and final.transcript_file_id is None
        resource = await stack.db.get_video_resource(TEST_VIDEO_ID)
        assert resource is not None and resource.has_native_transcript is None


@pytest.mark.asyncio
class TestSubtitleFailureSemantics:
    @pytest.mark.parametrize("managed", [False, True], ids=["downloader", "manager"])
    @pytest.mark.parametrize("incomplete_directory", [False, True], ids=["content-503", "directory-error"])
    async def test_subtitle_only_raises_specific_failure(self, stack, managed, incomplete_directory):
        if incomplete_directory:
            stack.fake.directory = {}
            reason = "Subtitle directory probe incomplete: captions missing or not a list"
        else:
            stack.fake.subtitle_status = 503
            reason = "503 Service Unavailable"
        args = (TEST_VIDEO_URL, TEST_VIDEO_ID, stack.tmp, False, True)
        if managed:
            with pytest.raises(AllDownloadersFailed, match=reason) as failed:
                await stack.manager.download_with_fallback(*args)
            assert len(failed.value.attempts) == 1 and reason in failed.value.attempts[0].message
        else:
            with pytest.raises(DownloaderError, match=reason) as failed:
                await stack.manager.downloaders[0].download_resources(*args)
            assert reason in failed.value.message
        assert failed.value.error_code == ErrorCode.DOWNLOAD_FAILED
        assert stack.fake.audio_requests == []
        assert [p["language_code"] for p in stack.fake.subtitle_requests] == ([] if incomplete_directory else ["en"])

    @pytest.mark.parametrize("include_audio", [False, True], ids=["subtitle-only", "mixed"])
    async def test_subtitle_directory_429_counts_toward_circuit_breaker(self, stack, include_audio):
        stack.fake.directory_status = 429
        manager = stack.manager
        manager.circuit_breakers["tikhub"].failure_threshold = 2
        args = (TEST_VIDEO_URL, TEST_VIDEO_ID, stack.tmp, include_audio, True)

        with pytest.raises(DownloaderError) as direct:
            await manager.downloaders[0].download_resources(*args)
        assert direct.value.error_code == ErrorCode.RATE_LIMITED
        assert direct.value.http_status_code == 429

        for count, state in [(1, "closed"), (2, "open")]:
            with pytest.raises(AllDownloadersFailed) as managed:
                await manager.download_with_fallback(*args)
            assert managed.value.error_code == ErrorCode.RATE_LIMITED
            summary = manager.get_circuit_breaker_states()["tikhub"]
            assert summary["failure_count"] == count
            assert summary["state"] == state

        requests = list(stack.fake.requests)
        with pytest.raises(AllDownloadersFailed, match="Circuit breaker open"):
            await manager.download_with_fallback(*args)
        assert stack.fake.requests == requests
        assert stack.fake.probes == [{"video_id": TEST_VIDEO_ID}] * 3
        assert stack.fake.subtitle_requests == []

    async def test_download_subtitle_raises_instead_of_returning_none(self, stack):
        stack.fake.subtitle_status = 503
        with pytest.raises(httpx.HTTPStatusError, match="503"):
            await stack.manager.downloaders[0]._download_subtitle("en", stack.tmp, TEST_VIDEO_ID)
        assert not (stack.tmp / f"{TEST_VIDEO_ID}.en.srt").exists()

    @pytest.mark.parametrize(("job_payload", "states", "polls", "reason"), [
        ({"status": "processing"}, [], 0, "without a job_id"),
        ({"status": "processing", "job_id": JOB_ID}, ["failed"], 1, "Unexpected caption job status"),
        ({"status": "processing", "job_id": JOB_ID}, [], 10, "exceeded 10 polls"),
    ], ids=["missing-job-id", "failed-job", "poll-limit"])
    async def test_caption_job_failure_not_cached(self, stack, monkeypatch, job_payload, states, polls, reason):
        monkeypatch.setattr("src.services.tikhub_service.CAPTION_POLL_INTERVAL", 0)
        stack.fake.job_payload = job_payload
        stack.fake.poll_states = list(states)
        downloader = stack.manager.downloaders[0]
        args = (TEST_VIDEO_URL, TEST_VIDEO_ID, stack.tmp, False, True)
        with pytest.raises(DownloaderError, match=reason):
            await downloader.download_resources(*args)
        assert len(stack.fake.params_for("get_video_captions_result")) == polls
        assert not (stack.tmp / f"{TEST_VIDEO_ID}.en.srt").exists()
        stack.fake.job_payload = {"status": "processing", "job_id": JOB_ID, "video_id": TEST_VIDEO_ID}
        stack.fake.poll_states = ["active", "completed"]
        result = await downloader.download_resources(*args)
        assert result.has_transcript is True
        assert result.transcript_path.read_text(encoding="utf-8") == SRT_CONTENT
        assert len(stack.fake.params_for("get_video_captions_result")) == polls + 2
        assert len(stack.fake.probes) == 1
        assert len(stack.fake.subtitle_requests) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("language_code", ["en", "a.en"])
async def test_service_and_ytdlp_fetch_known_language_without_probe(stack, monkeypatch, language_code):
    stack.fake.job_payload = {"video_id": TEST_VIDEO_ID, "status": "processing", "job_id": JOB_ID}
    stack.fake.poll_states = ["queued", "active", "completed"]
    monkeypatch.setattr("src.services.tikhub_service.CAPTION_POLL_INTERVAL", 0)
    real_client = httpx.AsyncClient
    monkeypatch.setattr("src.services.tikhub_service.httpx.AsyncClient", lambda **kwargs: real_client(
        transport=httpx.MockTransport(stack.fake.handle), **kwargs
    ))
    if language_code == "en":
        path = stack.tmp / "service.srt"
        await TikHubService(stack.settings).fetch_subtitle(TEST_VIDEO_ID, "en", path)
    else:
        downloader = YouTubeDownloader(stack.settings)
        path, provenance, _ = await downloader._fetch_subtitle_via_tikhub({
            "formats": [{"language": "en", "language_preference": 0, "acodec": "opus"}],
            "automatic_captions": {
                "zh-Hans": [{"url": "https://www.youtube.com/api/timedtext?lang=en&tlang=zh-Hans"}],
                "en-orig": [{"url": "https://www.youtube.com/api/timedtext?lang=en&kind=asr"}],
            },
        }, stack.tmp, TEST_VIDEO_ID)
        assert path.name == f"{TEST_VIDEO_ID}.a.en.srt"
        assert provenance.language == "en" and provenance.is_auto is True
    assert path.read_text(encoding="utf-8") == SRT_CONTENT
    assert stack.fake.probes == []
    assert stack.fake.subtitle_requests == [{"video_id": TEST_VIDEO_ID, "language_code": language_code, "format": "srt"}]
    assert len(stack.fake.params_for("get_video_captions_result")) == 3


@pytest.mark.asyncio
@pytest.mark.parametrize(("captions", "expected_refused"), [
    ({"subtitles": {"und": [{"url": "https://example.test/captions?lang=und"}]}}, True),
    ({"subtitles": {"live_chat": [{"url": "https://example.test/chat", "ext": "json3"}]}}, False),
])
async def test_ytdlp_tikhub_path_flags_only_real_catalogs(stack, captions, expected_refused):
    downloader = YouTubeDownloader(stack.settings)
    path, provenance, refused = await downloader._fetch_subtitle_via_tikhub({
        "formats": [{"language": "en", "language_preference": 0, "acodec": "opus"}], **captions,
    }, stack.tmp, TEST_VIDEO_ID)
    assert (path, provenance, refused) == (None, None, expected_refused)


def test_legacy_stream_download_method_removed() -> None:
    assert not hasattr(TikHubDownloader, "_download_audio")


def _caption_client(data: object) -> httpx.AsyncClient:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == f"{WEB_V2}/get_video_captions"
        return httpx.Response(200, json={"code": 200, "data": data})

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


@pytest.mark.asyncio
class TestSyncCaptionPayloadShapes:
    async def test_sync_object_content_and_legacy_string_are_unwrapped(self, stack):
        """生产实测：同步返回 data 为对象，SRT 位于 data.content；历史裸 str 仍兼容。"""
        fixture_data = SYNC_CAPTIONS_FIXTURE["data"]
        assert isinstance(fixture_data, dict)
        assert fixture_data["format"] == "srt"
        assert SRT_CONTENT.startswith("1\n00:00:01,000 --> 00:00:02,000\n")
        path = await stack.manager.downloaders[0]._download_subtitle("en", stack.tmp, TEST_VIDEO_ID)
        assert path.read_text(encoding="utf-8") == SRT_CONTENT
        assert stack.fake.subtitle_requests == [
            {"video_id": TEST_VIDEO_ID, "language_code": "en", "format": "srt"}
        ]

        async with _caption_client(SRT_CONTENT) as client:
            content = await fetch_caption_content(client, "tikhub-test-key", TEST_VIDEO_ID, "en")
        assert content == SRT_CONTENT

    @pytest.mark.parametrize(
        ("data", "shape"),
        [
            (
                {"video_id": TEST_VIDEO_ID, "language_code": "en", "language_name": "English",
                 "format": "srt"},
                "data=dict keys=['format', 'language_code', 'language_name', 'video_id']",
            ),
            ({"content": "   "}, "data=dict keys=['content']"),
            ([SRT_CONTENT], "data=list"),
            (42, "data=int"),
            (None, "data=NoneType"),
            ("  ", "data=str"),
        ],
        ids=["missing-content", "blank-content", "list", "int", "null", "blank-string"],
    )
    async def test_missing_caption_content_reports_payload_shape(self, data, shape):
        async with _caption_client(data) as client:
            with pytest.raises(TikHubError) as failed:
                await fetch_caption_content(client, "tikhub-test-key", TEST_VIDEO_ID, "en")
        # 只带类型与 keys，不得把响应正文或敏感值写进错误消息
        assert str(failed.value) == f"Missing SRT caption content ({shape})"
