"""
测试 TikHub 下载路径的 fetch_metadata()。

背景（外部 code review 第 8 轮，Codex P1）：Codex 指出 TikHubDownloader.
fetch_metadata() catch 所有异常返回 None，内容级终态错误（视频不存在/私有等）
永远无法向上传播给 DownloaderManager.get_metadata(raise_content_errors=True)。

调查结论：TikHub API 的 code != 200 错误响应只带一句自由文本 message，没有
文档化/可复现的错误分类体系（不像 audios/subtitles 子对象那样有稳定的 errorId
取值域）。仓库里没有任何历史代码、测试夹具或文档记录过 TikHub 对"私有/不存在/
地区限制"视频的具体错误信号长什么样。贸然按字符串猜测容易把瞬时错误（限流/
鉴权失败）误判为内容级终态错误，导致 precheck 永久拒绝一个其实可下载的视频，
风险高于收益。因此这里维持原有行为不变（catch 所有异常返回 None），只新增两类
覆盖：
1. 回归锁定：确认"能判定的程度做不到就维持现状"这个决策没有被后续修改悄悄推翻。
2. live_broadcast_content 显式置 None（"未知"，非"确认不是直播"）的新增字段。

成功场景使用 httpx.MockTransport 核对真实发出的请求；错误场景保留原回归。
"""

from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest
import pytest_asyncio

from src.config import Settings
from src.downloaders.tikhub_downloader import TikHubDownloader


TEST_VIDEO_ID = "dQw4w9WgXcQ"
TEST_VIDEO_URL = f"https://www.youtube.com/watch?v={TEST_VIDEO_ID}"


@pytest.fixture
def settings() -> Settings:
    return Settings(api_key="test-key", wecom_webhook_url="", tikhub_api_key="tikhub-test-key")


@pytest_asyncio.fixture
async def downloader(settings: Settings):
    downloader = TikHubDownloader(settings)
    try:
        yield downloader
    finally:
        await downloader.close()


class TestTikHubFetchMetadataSuccess:
    """成功路径：字段解析 + live_broadcast_content 显式置 None。"""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("author_field", ["author", "channel_name"])
    async def test_success_parses_fields_and_live_broadcast_content_is_none(
        self, downloader: TikHubDownloader, author_field: str
    ) -> None:
        # https://api.tikhub.io/openapi.json：get_video_info_v2 在 need_format=true 时
        # 将清洗后的 snake_case 字段放在 ResponseModel.data，而非原始 playerResponse。
        requests = []

        def handle(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            return httpx.Response(200, json={
                "code": 200,
                "data": {
                    "video_id": TEST_VIDEO_ID,
                    "title": "Test Video",
                    author_field: "Test Author",
                    "channel_id": "UC123",
                    "length_seconds": 120,
                    "live_status": "is_live",
                    "description": "Test description",
                    "upload_date": "2026-12-02",
                    "view_count": 420,
                    "thumbnails": [
                        {"url": "https://i.ytimg.com/test-small.jpg", "width": 120, "height": 90},
                        {"url": "https://i.ytimg.com/test.jpg", "width": 480, "height": 360},
                    ],
                },
            })

        await downloader.client.aclose()
        downloader.client = httpx.AsyncClient(transport=httpx.MockTransport(handle))
        result = await downloader.fetch_metadata(TEST_VIDEO_URL, TEST_VIDEO_ID)
        download = await downloader.download_resources(
            TEST_VIDEO_URL, TEST_VIDEO_ID, output_dir=Path("unused"),
            include_audio=False, include_transcript=False,
        )

        [request] = requests
        assert request.method == "GET"
        assert request.url.host == "api.tikhub.io"
        assert request.url.path == "/api/v1/youtube/web_v2/get_video_info_v2"
        assert dict(request.url.params) == {"video_id": TEST_VIDEO_ID, "need_format": "true"}
        assert len(request.url.params.multi_items()) == 2
        assert request.headers["Authorization"] == "Bearer tikhub-test-key"
        assert result is not None
        assert result["title"] == "Test Video"
        assert result["author"] == "Test Author"
        assert result["duration"] == 120
        # 虽然响应有 live_status，仍保持未知，让 manager 沿用既有的判定链。
        assert result["live_broadcast_content"] is None
        assert download.video_metadata.channel_id == "UC123"
        assert download.video_metadata.description == "Test description"
        assert download.video_metadata.upload_date == "2026-12-02"
        assert download.video_metadata.view_count == 420
        assert download.video_metadata.thumbnail == "https://i.ytimg.com/test.jpg"


class TestTikHubFetchMetadataErrorsPreserveExistingBehavior:
    """
    错误路径回归锁定：TikHub 无法可靠判定内容级错误，维持"全部吞掉返回 None"。

    与 ytdlp/youtube_data_api 不同——这里不新增任何 DownloaderError 抛出路径，
    这些用例的目的是确认该决策没有被后续修改意外推翻。
    """

    @pytest.mark.asyncio
    async def test_api_level_error_returns_none(self, downloader: TikHubDownloader) -> None:
        """TikHub API 返回 code != 200（如视频不存在）：仍返回 None，不抛出。"""
        response = httpx.Response(
            200,
            json={"code": 400, "message": "Video not found or removed"},
            request=httpx.Request("GET", TEST_VIDEO_URL),
        )
        downloader.client.get = AsyncMock(return_value=response)  # type: ignore[method-assign]

        result = await downloader.fetch_metadata(TEST_VIDEO_URL, TEST_VIDEO_ID)

        assert result is None

    @pytest.mark.asyncio
    async def test_http_403_returns_none(self, downloader: TikHubDownloader) -> None:
        """HTTP 层错误（如鉴权/限流触发的 403）：仍返回 None，不抛出。"""
        response = httpx.Response(
            403, text="Forbidden", request=httpx.Request("GET", TEST_VIDEO_URL)
        )
        downloader.client.get = AsyncMock(return_value=response)  # type: ignore[method-assign]

        result = await downloader.fetch_metadata(TEST_VIDEO_URL, TEST_VIDEO_ID)

        assert result is None

    @pytest.mark.asyncio
    async def test_network_error_returns_none(self, downloader: TikHubDownloader) -> None:
        downloader.client.get = AsyncMock(  # type: ignore[method-assign]
            side_effect=httpx.ConnectError("Network unreachable")
        )

        result = await downloader.fetch_metadata(TEST_VIDEO_URL, TEST_VIDEO_ID)

        assert result is None


class TestTikHubFetchMetadataAvailability:
    @pytest.mark.asyncio
    async def test_unavailable_without_api_key_returns_none(self) -> None:
        settings = Settings(api_key="test-key", wecom_webhook_url="", tikhub_api_key=None)
        downloader = TikHubDownloader(settings)
        try:
            assert await downloader.fetch_metadata(TEST_VIDEO_URL, TEST_VIDEO_ID) is None
        finally:
            await downloader.close()
