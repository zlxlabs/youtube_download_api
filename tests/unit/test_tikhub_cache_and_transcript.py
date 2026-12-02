"""TikHub 缓存能力隔离（#38 D1/G1）、字幕三态契约（#38 D2/G2）与死代码清理（#38 S3）。

测试策略：全部使用真实组件——DownloaderManager（仅配置 tikhub 一个下载器）、
TikHubDownloader、DownloadWorker、真实 SQLite（test_db fixture）、真实 FileService，
只在 HTTP 边界替换 transport（httpx.MockTransport），按「请求参数」合成 TikHub 响应。

覆盖的根因：
- D1：_api_cache 旧实现仅以 video_id 为键，前置 fetch_metadata（不带音频/字幕
  能力）写入的纯元数据缓存会被后续 download_resources 命中，导致音频报无直链、
  字幕误返确认无字幕。修复后缓存条目记录能力维度，超集才复用，否则带参重拉。
- D2：字幕轨存在但拉取/转换失败（如 HTTP 503）曾被折叠成 has_transcript=False，
  worker 据此向真实 SQLite 写入 has_native_transcript=0（确认无字幕）。修复后
  失败保持三态 None（未确认），仅在「上游明确返回空字幕列表」时才落 False。
- S3：旧流式 _download_audio 方法已删除（全仓零引用），这里加存在性守卫。
"""

import asyncio
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
import pytest_asyncio

from src.config import Settings
from src.core.worker import DownloadWorker
from src.db.models import ErrorCode, Task, TaskPriority, TaskStatus
from src.downloaders.exceptions import AllDownloadersFailed, DownloaderError
from src.downloaders.manager import DownloaderManager
from src.downloaders.tikhub_downloader import TikHubDownloader
from src.services.file_service import FileService
from src.utils.logger import logger as app_logger

TEST_VIDEO_ID = "dQw4w9WgXcQ"
TEST_VIDEO_URL = f"https://www.youtube.com/watch?v={TEST_VIDEO_ID}"

AUDIO_URL = "https://rr3---sn-test.googlevideo.com/videoplayback?id=test&ip=203.0.113.9"
SUBTITLE_URL = "https://www.youtube.com/api/timedtext?lang=en&fmt=json3"
AUDIO_CONTENT = b"\x00\x00\x00\x20ftypM4A fake-audio-payload"
SRT_CONTENT = "1\n00:00:01,000 --> 00:00:02,000\nhello from fixture\n"


def _video_info_payload(
    include_audio: bool,
    include_transcript: bool,
    subtitle_items: Optional[list[dict]],
) -> dict:
    """按能力维度合成 TikHub get_video_info 响应。

    语义对齐真实 API：未请求的能力维度不出现在响应里（旧缓存串用 bug 正是
    让「没有 audios/subtitles 键的响应」被音频/字幕请求命中）。
    """
    data: dict = {
        "title": "Cache Capability Test Video",
        "channel": {"name": "Fixture Channel", "id": "UCFIXTURE"},
        "lengthSeconds": 12,
        "description": "fixture description",
        "viewCount": 42,
        "thumbnails": [],
    }
    if include_audio:
        data["audios"] = {
            "errorId": "Success",
            "items": [
                {
                    "extension": "m4a",
                    "url": AUDIO_URL,
                    "sizeText": "0.01MB",
                    "isDrc": False,
                }
            ],
        }
    if include_transcript:
        items = subtitle_items if subtitle_items is not None else [
            {"code": "en", "url": SUBTITLE_URL}
        ]
        data["subtitles"] = {"errorId": "Success", "items": items}
    return {"code": 200, "data": data}


@dataclass
class FakeTikHubAPI:
    """记录全部请求并按请求参数合成响应的假 TikHub 传输层。"""

    subtitle_status: int = 200
    subtitle_items: Optional[list[dict]] = None
    subtitle_directory_override: Optional[dict] = None
    video_info_requests: list[httpx.Request] = field(default_factory=list)
    subtitle_api_requests: list[httpx.Request] = field(default_factory=list)
    audio_requests: list[httpx.Request] = field(default_factory=list)

    def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/get_video_info"):
            self.video_info_requests.append(request)
            params = request.url.params
            payload = _video_info_payload(
                include_audio=(params.get("audios") == "auto"),
                include_transcript=(params.get("subtitles") == "true"),
                subtitle_items=self.subtitle_items,
            )
            if (
                params.get("subtitles") == "true"
                and self.subtitle_directory_override is not None
            ):
                del payload["data"]["subtitles"]
                payload["data"].update(self.subtitle_directory_override)
            return httpx.Response(200, json=payload)
        if path.endswith("/get_video_subtitles"):
            self.subtitle_api_requests.append(request)
            if self.subtitle_status != 200:
                return httpx.Response(self.subtitle_status, text="Service Unavailable")
            return httpx.Response(200, json={"code": 200, "data": SRT_CONTENT})
        if "googlevideo.com" in path or "videoplayback" in path:
            self.audio_requests.append(request)
            return httpx.Response(200, content=AUDIO_CONTENT)
        return httpx.Response(404, text=f"unexpected request: {request.url}")


@dataclass
class TikHubStack:
    """一个测试内共享的真实组件集合（同一 TikHubDownloader 实例 => 同一缓存）。"""

    settings: Settings
    db: object
    tmp: Path
    fake: FakeTikHubAPI
    manager: DownloaderManager


def _make_settings(tmp_path: Path) -> Settings:
    """下载链只配置 tikhub，确保降级链/元数据链都只打到假传输层。"""
    return Settings(
        api_key="test-api-key",
        wecom_webhook_url="",
        tikhub_api_key="tikhub-test-key",
        metadata_priority="tikhub",
        transcript_only_priority="tikhub",
        audio_download_priority="tikhub",
        downloader_priority="tikhub",
        data_dir=tmp_path,
        file_retention_days=1,
        dry_run=False,
    )


@pytest_asyncio.fixture
async def stack(test_db, tmp_path: Path):
    """真实 DownloaderManager（仅 tikhub）+ 真实 SQLite + 假 HTTP 传输层。"""
    settings = _make_settings(tmp_path)
    fake = FakeTikHubAPI()
    manager = DownloaderManager(settings, test_db)
    assert [d.name for d in manager.downloaders] == ["tikhub"], (
        "测试前提：降级链上应只有 tikhub 一个下载器"
    )
    tikhub = manager.downloaders[0]
    original_client = tikhub.client
    tikhub.client = httpx.AsyncClient(
        transport=httpx.MockTransport(fake.handle),
        follow_redirects=True,
    )
    # TikHubService.fetch_subtitle 自建 httpx.AsyncClient（非下载器共享实例），
    # 同样注入假 transport，确保字幕转换请求也绝不外发真实网络。
    real_async_client = httpx.AsyncClient

    def _service_client_factory(*args, **kwargs):
        # 服务夹具的构造器替身只在调用方没指定 transport 时注入默认假传输层。
        kwargs.setdefault("transport", httpx.MockTransport(fake.handle))
        return real_async_client(*args, **kwargs)

    service_patcher = patch(
        "src.services.tikhub_service.httpx.AsyncClient", _service_client_factory
    )
    service_patcher.start()
    try:
        yield TikHubStack(
            settings=settings, db=test_db, tmp=tmp_path, fake=fake, manager=manager
        )
    finally:
        service_patcher.stop()
        await manager.close()
        await original_client.aclose()


def _make_worker(stack: TikHubStack) -> DownloadWorker:
    """真实 worker + 真实 FileService；队列入口/通知/回调用桩替身（非 HTTP 边界）。"""
    task_service = MagicMock()
    task_service.task_queue = MagicMock()
    task_service.task_queue.put = AsyncMock()
    worker = DownloadWorker(
        db=stack.db,
        settings=stack.settings,
        task_service=task_service,
        file_service=FileService(stack.db, stack.settings),
        callback_service=MagicMock(),
        notify_service=AsyncMock(),
        downloader_manager=stack.manager,
        metrics_collector=None,
    )
    worker._check_ip_ban_and_decide = AsyncMock(return_value=None)
    return worker


async def _run_task(
    stack: TikHubStack,
    worker: DownloadWorker,
    include_audio: bool,
    include_transcript: bool,
    task_id: str,
) -> Task:
    """创建真实任务行并驱动 worker._process_next_task 完整跑一轮，返回终态任务。"""
    task = Task(
        id=task_id,
        video_id=TEST_VIDEO_ID,
        video_url=TEST_VIDEO_URL,
        status=TaskStatus.PENDING,
        include_audio=include_audio,
        include_transcript=include_transcript,
        priority=TaskPriority.NORMAL,
        created_at=datetime.now(timezone.utc),
        retry_count=0,
    )
    await stack.db.create_task(task)
    worker.task_service.get_next_task = AsyncMock(return_value=task)
    worker._running = True
    with patch("src.core.worker.asyncio.sleep", new_callable=AsyncMock):
        await worker._process_next_task()
    final_task = await stack.db.get_task(task.id)
    assert final_task is not None
    return final_task


async def _files_for(stack: TikHubStack) -> dict:
    file_service = FileService(stack.db, stack.settings)
    return await file_service.get_all_files_for_video(TEST_VIDEO_ID)


def _assert_audio_bytes(stack: TikHubStack, files: dict) -> None:
    audio_record = files["audio"]
    assert audio_record is not None, "音频产物应正常交付落库"
    assert (stack.settings.data_dir / audio_record.filepath).read_bytes() == AUDIO_CONTENT


# ==================== G1: 缓存能力隔离与超集复用 ====================


class TestCacheCapabilityIsolation:
    @pytest.mark.asyncio
    async def test_metadata_only_cache_refetches_when_transcript_requested(
        self, stack: TikHubStack
    ) -> None:
        """元数据 -> 字幕：纯元数据缓存不得命中仅字幕请求，必须带参重拉并交付字幕。"""
        worker = _make_worker(stack)

        final = await _run_task(stack, worker, False, True, "t-meta-transcript")

        assert final.status == TaskStatus.COMPLETED
        reqs = stack.fake.video_info_requests
        assert len(reqs) == 2, "应恰好两次 video-info 请求：前置元数据 + 带字幕能力的重拉"
        assert reqs[0].url.params["audios"] == "false"
        assert reqs[0].url.params["subtitles"] == "false"
        assert reqs[1].url.params["audios"] == "false"
        assert reqs[1].url.params["subtitles"] == "true"
        files = await _files_for(stack)
        assert files["transcript"] is not None, "仅字幕任务应交付真实字幕文件"
        assert files["audio"] is None

    @pytest.mark.asyncio
    async def test_metadata_only_cache_refetches_when_audio_requested(
        self, stack: TikHubStack
    ) -> None:
        """元数据 -> 音频：纯元数据缓存不得命中音频请求，必须带参重拉并交付音频。"""
        worker = _make_worker(stack)

        final = await _run_task(stack, worker, True, False, "t-meta-audio")

        assert final.status == TaskStatus.COMPLETED
        reqs = stack.fake.video_info_requests
        assert len(reqs) == 2, "应恰好两次 video-info 请求：前置元数据 + 带音频能力的重拉"
        assert reqs[1].url.params["audios"] == "auto"
        assert reqs[1].url.params["subtitles"] == "false"
        files = await _files_for(stack)
        _assert_audio_bytes(stack, files)

    @pytest.mark.asyncio
    async def test_transcript_cached_entry_refetches_for_audio(
        self, stack: TikHubStack
    ) -> None:
        """仅字幕 -> 音频：仅含字幕能力的缓存条目不得复用给音频请求。"""
        worker = _make_worker(stack)

        first = await _run_task(stack, worker, False, True, "t1-transcript")
        assert first.status == TaskStatus.COMPLETED

        second = await _run_task(stack, worker, True, False, "t2-audio")
        assert second.status == TaskStatus.COMPLETED

        reqs = stack.fake.video_info_requests
        assert len(reqs) == 3, "第三阶段应针对音频能力重新发请求（字幕缓存不含音频）"
        assert reqs[2].url.params["audios"] == "auto"
        assert reqs[2].url.params["subtitles"] == "false"
        files = await _files_for(stack)
        _assert_audio_bytes(stack, files)
        assert files["transcript"] is not None


class TestCacheSupersetReuse:
    @pytest.mark.asyncio
    async def test_incomplete_directory_is_refetched_after_upstream_recovers(
        self, stack: TikHubStack
    ) -> None:
        downloader = stack.manager.downloaders[0]
        args = (TEST_VIDEO_URL, TEST_VIDEO_ID, stack.tmp, False, True)
        stack.fake.subtitle_directory_override = {
            "subtitles": {"errorId": "UpstreamError", "items": []}
        }
        with pytest.raises(DownloaderError, match="errorId='UpstreamError'"):
            await downloader.download_resources(*args)
        assert stack.fake.subtitle_api_requests == []

        stack.fake.subtitle_directory_override = None
        result = await downloader.download_resources(*args)

        assert [
            (r.url.params["video_id"], r.url.params["subtitles"])
            for r in stack.fake.video_info_requests
        ] == [(TEST_VIDEO_ID, "true"), (TEST_VIDEO_ID, "true")]
        assert result.has_transcript is True
        assert result.transcript_path is not None
        assert result.transcript_path.suffix == ".srt"
        assert result.transcript_path.read_text(encoding="utf-8") == SRT_CONTENT

    @pytest.mark.asyncio
    async def test_full_capability_cache_reused_for_transcript_only(
        self, stack: TikHubStack
    ) -> None:
        """对照：音频+字幕 -> 仅字幕，全能力缓存可复用，不再发 video-info 请求。"""
        out1 = stack.tmp / "out1"
        out1.mkdir()
        result1 = await stack.manager.download_with_fallback(
            TEST_VIDEO_URL, TEST_VIDEO_ID, out1, True, True
        )
        assert result1.audio_path is not None
        assert result1.transcript_path is not None
        assert len(stack.fake.video_info_requests) == 2

        out2 = stack.tmp / "out2"
        out2.mkdir()
        result2 = await stack.manager.download_with_fallback(
            TEST_VIDEO_URL, TEST_VIDEO_ID, out2, False, True
        )
        assert result2.has_transcript is True
        assert result2.transcript_path is not None
        assert len(stack.fake.video_info_requests) == 2, (
            "全能力缓存应被仅字幕请求复用，不得重复发 video-info 网络请求"
        )

    @pytest.mark.asyncio
    async def test_late_metadata_response_does_not_replace_full_cache(
        self, stack: TikHubStack
    ) -> None:
        downloader = stack.manager.downloaders[0]
        metadata_requested = asyncio.Event()
        release_metadata = asyncio.Event()

        async def hold_metadata(request: httpx.Request) -> httpx.Response:
            response = stack.fake.handle(request)
            if request.url.params.get("videos") == "true":
                metadata_requested.set()
                await release_metadata.wait()
            return response

        async with httpx.AsyncClient(transport=httpx.MockTransport(hold_metadata)) as client:
            with patch.object(downloader, "client", client):
                async with asyncio.timeout(5), asyncio.TaskGroup() as race:
                    metadata = race.create_task(
                        downloader.fetch_metadata(TEST_VIDEO_URL, TEST_VIDEO_ID)
                    )
                    await metadata_requested.wait()
                    await downloader.download_resources(
                        TEST_VIDEO_URL, TEST_VIDEO_ID, stack.tmp / "full", True, True
                    )
                    release_metadata.set()

                assert metadata.result() is not None
                reused = await downloader.download_resources(
                    TEST_VIDEO_URL, TEST_VIDEO_ID, stack.tmp / "reuse", True, True
                )
        assert [
            (r.url.params["audios"], r.url.params["subtitles"])
            for r in stack.fake.video_info_requests
        ] == [("false", "false"), ("auto", "true")]
        assert reused.audio_path is not None
        assert reused.audio_path.read_bytes() == AUDIO_CONTENT
        assert reused.transcript_path is not None

    @pytest.mark.asyncio
    async def test_same_capability_repeat_reuses_cache(self, stack: TikHubStack) -> None:
        """对照：同能力重复请求可复用合格缓存，不重复发网络请求。"""
        out1 = stack.tmp / "out1"
        out1.mkdir()
        result1 = await stack.manager.download_with_fallback(
            TEST_VIDEO_URL, TEST_VIDEO_ID, out1, True, False
        )
        assert result1.audio_path is not None
        assert len(stack.fake.video_info_requests) == 2

        out2 = stack.tmp / "out2"
        out2.mkdir()
        result2 = await stack.manager.download_with_fallback(
            TEST_VIDEO_URL, TEST_VIDEO_ID, out2, True, False
        )
        assert result2.audio_path is not None
        assert len(stack.fake.video_info_requests) == 2, (
            "同能力重复请求应命中缓存，不得重复发 video-info 网络请求"
        )


# ==================== G2: 字幕三态契约 ====================


@pytest.fixture
def loguru_messages():
    """捕获 loguru 消息正文（loguru 不接入 pytest caplog，需挂临时 sink）。"""
    messages: list[str] = []
    sink_id = app_logger.add(
        lambda message: messages.append(message.record["message"]), level="ERROR"
    )
    yield messages
    app_logger.remove(sink_id)


class TestTranscriptTristateThroughWorker:
    @pytest.mark.asyncio
    async def test_subtitle_fetch_503_keeps_unknown_state_and_delivers_audio(
        self, stack: TikHubStack, loguru_messages: list[str]
    ) -> None:
        """有字幕轨 + 拉取 503：has_native_transcript 必须保持 None，音频照常交付。"""
        stack.fake.subtitle_status = 503
        worker = _make_worker(stack)

        final = await _run_task(stack, worker, True, True, "t-503")

        assert final.status == TaskStatus.COMPLETED, "字幕拉取失败不得阻断音频交付"
        assert len(stack.fake.subtitle_api_requests) == 1, "字幕轨存在，转换 API 应被真实调用"
        resource = await stack.db.get_video_resource(TEST_VIDEO_ID)
        assert resource is not None
        assert resource.has_native_transcript is None, (
            "有轨但拉取失败必须保持未确认（None），不得写成确认无字幕（False/0）"
        )
        files = await _files_for(stack)
        _assert_audio_bytes(stack, files)
        assert files["transcript"] is None
        assert any(
            "Subtitle request failed" in message
            and "Subtitle fetch failed via TikHub conversion API" in message
            for message in loguru_messages
        ), "失败必须留明确 error 日志（失败可见性）"

        result = await stack.manager.download_with_fallback(
            TEST_VIDEO_URL, TEST_VIDEO_ID, stack.tmp / "mixed-result", True, True
        )
        assert result.partial_success is True
        assert result.has_transcript is None
        assert result.transcript_error == "Subtitle fetch failed via TikHub conversion API"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("override", "reason"),
        [
            ({}, "subtitles missing or not an object"),
            ({"subtitles": []}, "subtitles missing or not an object"),
            ({"subtitles": {"errorId": "UpstreamError", "items": []}}, "errorId='UpstreamError'"),
            ({"subtitles": {"errorId": "Success"}}, "subtitles.items missing or not a list"),
            ({"subtitles": {"errorId": "Success", "items": {}}}, "subtitles.items missing or not a list"),
        ],
        ids=["missing-subtitles", "not-an-object", "upstream-error", "missing-items", "not-a-list"],
    )
    async def test_incomplete_subtitle_directory_keeps_unknown_and_delivers_audio(
        self, stack: TikHubStack, loguru_messages: list[str], override: dict, reason: str
    ) -> None:
        stack.fake.subtitle_directory_override = override
        final = await _run_task(stack, _make_worker(stack), True, True, "t-incomplete")

        assert final.status == TaskStatus.COMPLETED
        resource = await stack.db.get_video_resource(TEST_VIDEO_ID)
        assert resource is not None
        assert resource.has_native_transcript is None
        files = await _files_for(stack)
        _assert_audio_bytes(stack, files)
        assert files["transcript"] is None
        assert stack.fake.subtitle_api_requests == []
        assert stack.fake.video_info_requests[-1].url.params["subtitles"] == "true"
        assert any(
            f"Subtitle directory probe incomplete: {reason}" in msg for msg in loguru_messages
        )

    @pytest.mark.asyncio
    async def test_non_object_subtitle_entry_keeps_unknown_and_delivers_audio(
        self, stack: TikHubStack, loguru_messages: list[str]
    ) -> None:
        stack.fake.subtitle_directory_override = {
            "subtitles": {"errorId": "Success", "items": [None]}
        }
        final = await _run_task(stack, _make_worker(stack), True, True, "t-null-entry")

        assert final.status == TaskStatus.COMPLETED
        resource = await stack.db.get_video_resource(TEST_VIDEO_ID)
        assert resource is not None
        assert resource.has_native_transcript is None
        files = await _files_for(stack)
        _assert_audio_bytes(stack, files)
        assert files["transcript"] is None
        assert stack.fake.subtitle_api_requests == []
        reason = "Subtitle directory probe incomplete: subtitles.items contains a non-object entry"
        assert any(reason in message for message in loguru_messages)

        with pytest.raises(DownloaderError) as failed:
            await stack.manager.downloaders[0].download_resources(
                TEST_VIDEO_URL, TEST_VIDEO_ID, stack.tmp, False, True
            )
        assert failed.value.message == reason
        assert failed.value.error_code == ErrorCode.DOWNLOAD_FAILED
        assert [
            (r.url.params["audios"], r.url.params["subtitles"])
            for r in stack.fake.video_info_requests
        ] == [("false", "false"), ("auto", "true"), ("false", "true")]

    @pytest.mark.asyncio
    async def test_empty_subtitle_list_confirms_absent(
        self, stack: TikHubStack
    ) -> None:
        """上游成功返回空字幕列表：明确确认无字幕，允许落 False/0。"""
        stack.fake.subtitle_items = []
        worker = _make_worker(stack)

        final = await _run_task(stack, worker, True, True, "t-empty")

        assert final.status == TaskStatus.COMPLETED
        assert stack.fake.subtitle_api_requests == [], "无轨时不应调用字幕转换 API"
        resource = await stack.db.get_video_resource(TEST_VIDEO_ID)
        assert resource is not None
        assert resource.has_native_transcript is False
        files = await _files_for(stack)
        _assert_audio_bytes(stack, files)
        assert files["transcript"] is None

    @pytest.mark.asyncio
    async def test_subtitle_200_confirms_present_and_writes_file(
        self, stack: TikHubStack
    ) -> None:
        """有字幕轨 + 200 正常返回：落 True/1 且写出字幕文件。"""
        worker = _make_worker(stack)

        final = await _run_task(stack, worker, True, True, "t-200")

        assert final.status == TaskStatus.COMPLETED
        resource = await stack.db.get_video_resource(TEST_VIDEO_ID)
        assert resource is not None
        assert resource.has_native_transcript is True
        files = await _files_for(stack)
        assert files["transcript"] is not None
        transcript_record = files["transcript"]
        transcript_path = stack.settings.data_dir / transcript_record.filepath
        assert transcript_path.exists()
        assert transcript_path.read_text(encoding="utf-8") == SRT_CONTENT
        _assert_audio_bytes(stack, files)


# ==================== D2 单元级 + S3 死代码守卫 ====================


class TestSubtitleFailureSemantics:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("managed", [False, True], ids=["downloader", "manager"])
    @pytest.mark.parametrize(
        "incomplete_directory", [False, True], ids=["conversion-503", "directory-error"]
    )
    async def test_subtitle_only_raises_specific_failure(
        self, stack: TikHubStack, managed: bool, incomplete_directory: bool
    ) -> None:
        if incomplete_directory:
            stack.fake.subtitle_directory_override = {}
            reason = "Subtitle directory probe incomplete: subtitles missing or not an object"
        else:
            stack.fake.subtitle_status = 503
            reason = "Subtitle fetch failed via TikHub conversion API"

        args = (TEST_VIDEO_URL, TEST_VIDEO_ID, stack.tmp, False, True)
        if managed:
            with pytest.raises(AllDownloadersFailed, match=reason) as failed:
                await stack.manager.download_with_fallback(*args)
            assert [attempt.message for attempt in failed.value.attempts] == [reason]
        else:
            with pytest.raises(DownloaderError) as failed:
                await stack.manager.downloaders[0].download_resources(*args)
            assert failed.value.message == reason
        assert failed.value.error_code == ErrorCode.DOWNLOAD_FAILED
        assert stack.fake.audio_requests == []
        assert [r.url.params["subtitle_url"] for r in stack.fake.subtitle_api_requests] == (
            [] if incomplete_directory else [SUBTITLE_URL]
        )

    @pytest.mark.asyncio
    async def test_download_subtitle_raises_instead_of_returning_none(
        self, tmp_path: Path
    ) -> None:
        """D2 机制锁：字幕轨存在但拉取失败时 _download_subtitle 必须抛错，不得返回 None。"""
        settings = _make_settings(tmp_path)
        downloader = TikHubDownloader(settings)
        fake = FakeTikHubAPI(subtitle_status=503)
        downloader.client = httpx.AsyncClient(transport=httpx.MockTransport(fake.handle))
        real_async_client = httpx.AsyncClient

        def _service_client_factory(*args, **kwargs):
            kwargs.pop("transport", None)
            return real_async_client(transport=httpx.MockTransport(fake.handle), **kwargs)

        try:
            with patch(
                "src.services.tikhub_service.httpx.AsyncClient", _service_client_factory
            ):
                with pytest.raises(DownloaderError):
                    await downloader._download_subtitle(
                        {"code": "en", "url": SUBTITLE_URL}, tmp_path, TEST_VIDEO_ID
                    )
        finally:
            await downloader.client.aclose()


class TestDeadCodeRemoval:
    def test_legacy_stream_download_method_removed(self) -> None:
        """S3：旧流式 _download_audio 已删除，活跃路径只用 chunked/simple。"""
        assert not hasattr(TikHubDownloader, "_download_audio")
