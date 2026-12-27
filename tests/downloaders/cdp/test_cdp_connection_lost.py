"""验证下载异常与共享 Browser 生命周期隔离。"""

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest
from playwright.async_api import Error as PlaywrightError

from src.config import Settings
from src.db.models import ErrorCode
from src.downloaders.cdp import downloader as cdp
from src.downloaders.cdp.models import AudioInfo, ExtractedInfo
from src.downloaders.exceptions import DownloaderError


@pytest.fixture
def connection(monkeypatch, tmp_path):
    monkeypatch.setattr(cdp.CDPDownloader, "_browser_lock", None)
    monkeypatch.setattr(cdp.CDPDownloader, "_cdp_health_status", {})
    browser = MagicMock(contexts=[MagicMock()])
    browser.is_connected.return_value = True
    driver = AsyncMock()
    monkeypatch.setattr(cdp.CDPDownloader, "_browser", browser)
    monkeypatch.setattr(cdp.CDPDownloader, "_playwright", driver)
    factory = MagicMock()
    factory.return_value.start = AsyncMock()
    monkeypatch.setattr(cdp, "async_playwright", factory)
    settings = Settings(
        _env_file=None, api_key="test-key", data_dir=tmp_path, cdp_enabled=True,
        cdp_urls="http://cdp.test:9222", cdp_human_behavior_enabled=False,
        cdp_circuit_failure_threshold=1,
    )
    return cdp.CDPDownloader(settings), browser, driver, factory


@pytest.mark.asyncio
@pytest.mark.parametrize("message", ["media connection closed", "the handler is closed"])
async def test_video_failure_keeps_live_browser_and_does_not_pause_cdp(connection, tmp_path, monkeypatch, message):
    downloader, browser, driver, factory = connection
    video_failure = DownloaderError(message=message, error_code=ErrorCode.CDP_DOWNLOAD_FAILED, downloader="cdp")
    page = MagicMock(close=AsyncMock())
    monkeypatch.setattr(downloader._behavior_simulator, "quick_fetch_data", AsyncMock(
        return_value=(page, tmp_path / "unused", {}, None, []),
    ))
    monkeypatch.setattr(downloader, "_sync_cookie_to_shared_location", AsyncMock())
    audio = AudioInfo("https://example.test/audio", None, "webm", "test", None, "webm")
    monkeypatch.setattr(downloader._audio_downloader, "extract_video_info", AsyncMock(
        return_value=ExtractedInfo(audio),
    ))
    monkeypatch.setattr(downloader._audio_downloader, "download_audio", AsyncMock(side_effect=video_failure))
    warn = MagicMock(wraps=cdp.logger.warning)
    monkeypatch.setattr(cdp.logger, "warning", warn)

    with pytest.raises(DownloaderError) as failure:
        await downloader.download_resources("https://example.test/video", "test", tmp_path)

    assert failure.value is video_failure
    assert (cdp.CDPDownloader._browser is browser, downloader.is_available) == (True, True)
    assert not any("Circuit breaker OPEN" in call.args[0] for call in warn.call_args_list)
    assert (await downloader._get_browser())[0] is browser
    driver.stop.assert_not_awaited()
    factory.assert_not_called()


@pytest.mark.asyncio
async def test_late_error_from_old_browser_does_not_clear_replacement(connection, tmp_path, monkeypatch):
    downloader, old_browser, old_driver, factory = connection
    entered = asyncio.Event()
    release = asyncio.Event()

    async def old_context(browser):
        assert browser is old_browser
        entered.set()
        await release.wait()
        raise PlaywrightError("Target page, context or browser has been closed")

    monkeypatch.setattr(downloader, "_get_or_create_context", old_context)
    new_browser = MagicMock()
    new_browser.is_connected.return_value = True
    new_driver = factory.return_value.start.return_value
    new_driver.chromium.connect_over_cdp.return_value = new_browser

    task = asyncio.create_task(downloader.download_resources("https://example.test/video", "test", tmp_path))
    await entered.wait()
    old_browser.is_connected.return_value = False
    assert (await downloader._get_browser())[0] is new_browser
    old_driver.stop.assert_awaited_once()
    release.set()
    with pytest.raises(PlaywrightError, match="Target.*closed"):
        await task

    assert cdp.CDPDownloader._browser is new_browser
    assert (await downloader._get_browser())[0] is new_browser
    new_driver.stop.assert_not_awaited()
    factory.assert_called_once()
