from unittest.mock import AsyncMock, MagicMock

import pytest
import pytest_asyncio
import yt_dlp
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from src.api import video_info_routes
from src.config import get_settings
from src.db.models import ErrorCode
from src.downloaders.base import BaseDownloader
from src.downloaders.exceptions import DownloaderError
from src.downloaders.manager import DownloaderManager
from src.downloaders.ytdlp_downloader import YtdlpDownloader


VIDEO_ID = "abcDEF12345"
VIDEO_URL = f"https://www.youtube.com/watch?v={VIDEO_ID}"
INFO_PATH = f"/api/v1/videos/{VIDEO_ID}/info"
REGION_BLOCKED = ErrorCode.VIDEO_REGION_BLOCKED
NETWORK_ERROR = ErrorCode.NETWORK_ERROR


@pytest.fixture
def downloaders():
    stubs = []
    for name in ("ytdlp", "tikhub"):
        stub = MagicMock(spec=BaseDownloader)
        stub.name = name
        stub.fetch_metadata = AsyncMock(return_value=None)
        stub.should_retry.return_value = False
        stubs.append(stub)
    return stubs


@pytest.fixture
def manager(test_settings, test_db, downloaders, monkeypatch):
    test_settings.metadata_priority = ",".join(d.name for d in downloaders)
    test_settings.circuit_breaker_enabled = False
    monkeypatch.setattr(DownloaderManager, "_init_downloaders", lambda self: downloaders)
    return DownloaderManager(test_settings, db=test_db)


@pytest.fixture
def ytdlp_extract_info(test_settings, manager, monkeypatch):
    manager.downloaders[0] = YtdlpDownloader(test_settings)
    ydl = MagicMock()
    monkeypatch.setattr("src.core.downloader.yt_dlp.YoutubeDL", ydl)
    return ydl.return_value.__enter__.return_value.extract_info


@pytest_asyncio.fixture
async def client(test_settings, test_db, manager):
    app = FastAPI()
    app.include_router(video_info_routes.router)
    app.dependency_overrides[get_settings] = lambda: test_settings
    app.dependency_overrides[video_info_routes.get_database] = lambda: test_db
    app.dependency_overrides[video_info_routes.get_downloader_manager] = lambda: manager
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://testserver",
        headers={"X-API-Key": test_settings.api_key},
    ) as http_client:
        yield http_client


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error_code", "status_code", "detail"),
    [
        (ErrorCode.VIDEO_UNAVAILABLE, 404, f"Video not found: {VIDEO_ID}"),
        (ErrorCode.VIDEO_PRIVATE, 403, f"Video is private: {VIDEO_ID}"),
        (REGION_BLOCKED, 451, f"Video is blocked in your region: {VIDEO_ID}"),
    ],
)
async def test_video_info_propagates_content_error(
    client, downloaders, error_code, status_code, detail
):
    for downloader in downloaders:
        downloader.fetch_metadata.side_effect = DownloaderError(
            message="cannot fetch video", error_code=error_code, downloader=downloader.name
        )

    response = await client.get(INFO_PATH)

    first, second = downloaders
    first.fetch_metadata.assert_awaited_once_with(VIDEO_URL, VIDEO_ID)
    if error_code == REGION_BLOCKED:
        second.fetch_metadata.assert_awaited_once_with(VIDEO_URL, VIDEO_ID)
    else:
        second.fetch_metadata.assert_not_awaited()
    assert response.status_code == status_code
    assert response.json() == {"detail": detail}


@pytest.mark.asyncio
async def test_video_info_propagates_real_ytdlp_region_block(client, manager, ytdlp_extract_info):
    manager.downloaders.pop()  # TikHub 未启用，不计入实际尝试的出口。
    ytdlp_extract_info.side_effect = yt_dlp.utils.DownloadError(
        "ERROR: [youtube] abcDEF12345: This video is not available in your country"
    )

    response = await client.get(INFO_PATH)

    ytdlp_extract_info.assert_called_once_with(VIDEO_URL, download=False)
    assert response.status_code == 451
    assert response.json() == {"detail": f"Video is blocked in your region: {VIDEO_ID}"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("message", "error_code"),
    [
        ("This live event will begin in 2 hours", ErrorCode.VIDEO_LIVE_STREAM),
        ("Sign in to confirm your age", ErrorCode.VIDEO_AGE_RESTRICTED),
    ],
    ids=["live", "age-restricted"],
)
async def test_video_info_tries_next_exit_after_real_ytdlp_content_error(
    client, manager, downloaders, ytdlp_extract_info, message, error_code
):
    ytdlp_extract_info.side_effect = yt_dlp.utils.DownloadError(f"ERROR: [youtube] {VIDEO_ID}: {message}")
    tikhub = downloaders[1]
    tikhub.fetch_metadata.return_value = {"title": "Available on TikHub"}

    with pytest.raises(DownloaderError) as exc_info:
        await manager.get_metadata(VIDEO_URL, VIDEO_ID, raise_content_errors=True)
    assert exc_info.value.error_code == error_code
    tikhub.fetch_metadata.assert_not_awaited()
    ytdlp_extract_info.reset_mock()

    response = await client.get(INFO_PATH)

    ytdlp_extract_info.assert_called_once_with(VIDEO_URL, download=False)
    tikhub.fetch_metadata.assert_awaited_once_with(VIDEO_URL, VIDEO_ID)
    assert response.status_code == 200
    assert response.json()["video_info"]["title"] == "Available on TikHub"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("first_error", "second_error"),
    [
        (NETWORK_ERROR, NETWORK_ERROR),
        (REGION_BLOCKED, NETWORK_ERROR),
        (REGION_BLOCKED, None),
    ],
    ids=["both-temporary", "blocked-and-temporary", "blocked-and-empty"],
)
async def test_video_info_returns_503_without_conclusive_content_error(
    client, downloaders, first_error, second_error
):
    for downloader, error_code in zip(downloaders, (first_error, second_error), strict=True):
        if error_code is not None:
            downloader.fetch_metadata.side_effect = DownloaderError(
                message=error_code.value, error_code=error_code, downloader=downloader.name
            )

    response = await client.get(INFO_PATH)

    for downloader in downloaders:
        downloader.fetch_metadata.assert_awaited_with(VIDEO_URL, VIDEO_ID)
    assert response.status_code == 503
    assert response.json() == {
        "detail": "Unable to fetch video metadata. All downloaders unavailable: "
        "All downloaders failed to fetch metadata",
    }


@pytest.mark.asyncio
async def test_video_info_can_fetch_metadata_after_one_region_block(client, downloaders):
    first, second = downloaders
    first.fetch_metadata.side_effect = DownloaderError(
        message="blocked at this exit", error_code=REGION_BLOCKED, downloader=first.name
    )
    second.fetch_metadata.return_value = {"title": "Available on another exit"}

    response = await client.get(INFO_PATH)

    first.fetch_metadata.assert_awaited_once_with(VIDEO_URL, VIDEO_ID)
    second.fetch_metadata.assert_awaited_once_with(VIDEO_URL, VIDEO_ID)
    assert response.status_code == 200
    assert response.json()["video_info"]["title"] == "Available on another exit"


@pytest.mark.asyncio
async def test_manager_region_error_remains_opt_in(manager, downloaders):
    for downloader in downloaders:
        downloader.fetch_metadata.side_effect = DownloaderError(
            message="blocked here", error_code=REGION_BLOCKED, downloader=downloader.name
        )

    assert await manager.get_metadata(VIDEO_URL, VIDEO_ID, raise_content_errors=True) is None
    for downloader in downloaders:
        downloader.fetch_metadata.assert_awaited_once_with(VIDEO_URL, VIDEO_ID)
