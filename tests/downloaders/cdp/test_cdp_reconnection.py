"""
测试 CDP 下载器的浏览器重连功能。

验证当浏览器连接断开时，下载器能够自动检测并重新连接。
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from playwright.async_api import Error as PlaywrightError

from src.config import Settings
from src.downloaders.cdp import downloader as cdp
from src.downloaders.cdp.downloader import CDPDownloader


@pytest.fixture(autouse=True)
def isolated_browser_state(monkeypatch):
    for attr, value in {"_browser": None, "_playwright": None, "_browser_lock": None, "_cdp_health_status": {}}.items():
        monkeypatch.setattr(CDPDownloader, attr, value)


@pytest.fixture
def settings():
    """创建测试配置。"""
    return Settings(
        api_key="test-key",
        cdp_enabled=True,
        cdp_urls="http://localhost:9222",
        cdp_timeout=10,
    )


@pytest.mark.asyncio
async def test_address_circuit_skips_failed_endpoint_until_timeout(settings, monkeypatch):
    primary, backup = "http://primary.test:9222", "http://backup.test:9222"
    settings.cdp_urls = f"{primary},{backup}"
    settings.cdp_circuit_failure_threshold = 1
    now = 1000.0
    monkeypatch.setattr(cdp, "time", SimpleNamespace(time=lambda: now))
    downloader = CDPDownloader(settings)
    browser = MagicMock()
    browser.is_connected.return_value = False
    failed, secondary, recovered = AsyncMock(), AsyncMock(), AsyncMock()
    failed.chromium.connect_over_cdp.side_effect = RuntimeError("connection refused")
    secondary.chromium.connect_over_cdp.return_value = browser
    factory = MagicMock()
    factory.return_value.start = AsyncMock(side_effect=[failed, secondary, secondary, recovered])
    monkeypatch.setattr(cdp, "async_playwright", factory)

    assert (await downloader._get_browser())[1] == backup
    failed.chromium.connect_over_cdp.assert_awaited_once_with(primary, timeout=10000)
    failed.stop.assert_awaited_once()
    assert downloader.is_available
    assert (await downloader._get_browser())[1] == backup
    assert secondary.chromium.connect_over_cdp.await_args_list == [((backup,), {"timeout": 10000})] * 2

    now += settings.cdp_circuit_timeout
    assert (await downloader._get_browser())[1] == primary
    recovered.chromium.connect_over_cdp.assert_awaited_once_with(primary, timeout=10000)


@pytest.mark.asyncio
async def test_browser_reconnection_when_disconnected(settings):
    """测试当浏览器断开连接时，能够自动重新连接。"""
    downloader = CDPDownloader(settings)

    # 模拟一个已断开连接的浏览器
    mock_browser_disconnected = MagicMock()
    mock_browser_disconnected.is_connected.return_value = False

    # 模拟一个新的健康浏览器
    mock_browser_new = MagicMock()
    mock_browser_new.is_connected.return_value = True
    mock_context = AsyncMock()
    mock_browser_new.new_context = AsyncMock(return_value=mock_context)

    with patch("src.downloaders.cdp.downloader.async_playwright") as mock_playwright:
        # 设置初始状态：存在一个已断开的浏览器
        CDPDownloader._browser = mock_browser_disconnected
        cdp_url = settings.cdp_url_list[0]
        downloader._cdp_health_status[cdp_url].is_healthy = True

        # 模拟 Playwright 连接
        mock_pw_instance = AsyncMock()
        mock_pw_instance.chromium.connect_over_cdp = AsyncMock(return_value=mock_browser_new)
        mock_playwright.return_value.start = AsyncMock(return_value=mock_pw_instance)

        # 调用 _get_browser，应该检测到断开并重新连接
        browser, cdp_url = await downloader._get_browser()

        # 验证
        assert browser == mock_browser_new
        assert browser.is_connected()
        assert mock_browser_disconnected.is_connected.called
        assert mock_pw_instance.chromium.connect_over_cdp.called


@pytest.mark.asyncio
async def test_browser_keeps_connection_when_connected(settings):
    """测试当浏览器保持连接时，不会重新建立连接。"""
    downloader = CDPDownloader(settings)

    # 模拟一个已连接的浏览器
    mock_browser = MagicMock()
    mock_browser.is_connected.return_value = True

    with patch("src.downloaders.cdp.downloader.async_playwright") as mock_playwright:
        # 设置初始状态：存在一个健康的浏览器
        CDPDownloader._browser = mock_browser
        cdp_url = settings.cdp_url_list[0]
        downloader._cdp_health_status[cdp_url].is_healthy = True

        # 调用 _get_browser
        browser, cdp_url = await downloader._get_browser()

        # 验证：返回现有浏览器，没有重新连接
        assert browser == mock_browser
        assert browser.is_connected()
        assert not mock_playwright.called  # 不应该尝试重新连接


@pytest.mark.asyncio
@pytest.mark.parametrize("connected", [True, False], ids=["page-closed", "browser-disconnected"])
async def test_error_uses_browser_status_not_playwright_page_error(settings, tmp_path, connected):
    downloader = CDPDownloader(settings)
    browser = MagicMock(contexts=[])
    browser.is_connected.return_value = True
    driver = AsyncMock()
    CDPDownloader._browser = browser
    CDPDownloader._playwright = driver

    async def new_context_error(**kwargs):
        browser.is_connected.return_value = connected
        if connected:
            raise PlaywrightError("Target page, context or browser has been closed")
        raise PlaywrightError("operation failed")

    browser.new_context = new_context_error
    with patch("src.downloaders.cdp.downloader.async_playwright") as factory:
        factory.return_value.start = AsyncMock()
        replacement = factory.return_value.start.return_value.chromium.connect_over_cdp.return_value
        with pytest.raises(PlaywrightError, match="Target.*closed|operation failed"):
            await downloader.download_resources("https://example.test/video", "test", tmp_path)

        if connected:
            assert CDPDownloader._browser is browser
            assert (await downloader._get_browser())[0] is browser
            driver.stop.assert_not_awaited()
            factory.assert_not_called()
        else:
            assert CDPDownloader._browser is None
            assert (await downloader._get_browser())[0] is replacement
            driver.stop.assert_awaited_once()
            factory.return_value.start.assert_awaited_once()


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
