from unittest.mock import AsyncMock, MagicMock

import pytest
import pytest_asyncio
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from src.api import video_info_routes
from src.config import get_settings
from src.db.models import ErrorCode
from src.downloaders.base import BaseDownloader
from src.downloaders.exceptions import DownloaderError
from src.downloaders.manager import DownloaderManager


VIDEO_ID = "abcDEF12345"
VIDEO_URL = f"https://www.youtube.com/watch?v={VIDEO_ID}"
INFO_PATH = f"/api/v1/videos/{VIDEO_ID}/info"


@pytest.fixture
def downloader():
    stub = MagicMock(spec=BaseDownloader)
    stub.name = "ytdlp"
    stub.fetch_metadata = AsyncMock()
    stub.should_retry.return_value = False
    return stub


@pytest_asyncio.fixture
async def client(test_settings, test_db, downloader, monkeypatch):
    test_settings.metadata_priority = downloader.name
    test_settings.circuit_breaker_enabled = False
    monkeypatch.setattr(DownloaderManager, "_init_downloaders", lambda self: [downloader])
    manager = DownloaderManager(test_settings, db=test_db)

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
    ],
)
async def test_video_info_propagates_content_error(client, downloader, error_code, status_code, detail):
    downloader.fetch_metadata.side_effect = DownloaderError(
        message="cannot fetch video", error_code=error_code, downloader=downloader.name
    )

    response = await client.get(INFO_PATH)

    downloader.fetch_metadata.assert_awaited_once_with(VIDEO_URL, VIDEO_ID)
    assert response.status_code == status_code
    assert response.json() == {"detail": detail}


@pytest.mark.asyncio
async def test_video_info_returns_503_when_all_downloaders_fail_temporarily(client, downloader):
    downloader.fetch_metadata.side_effect = DownloaderError(
        message="temporary network failure",
        error_code=ErrorCode.NETWORK_ERROR,
        downloader=downloader.name,
    )

    response = await client.get(INFO_PATH)

    downloader.fetch_metadata.assert_awaited_once_with(VIDEO_URL, VIDEO_ID)
    assert response.status_code == 503
    assert response.json() == {
        "detail": "Unable to fetch video metadata. All downloaders unavailable: "
        "All downloaders failed to fetch metadata",
    }
