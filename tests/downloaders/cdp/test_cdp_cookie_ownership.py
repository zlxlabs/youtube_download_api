"""临时 Cookie 必须活到最后一个主流程消费者结束。"""

import asyncio
import threading
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.config import Settings
from src.downloaders.cdp.downloader import CDPDownloader
from src.downloaders.cdp.models import ExtractedInfo, SubtitleInfo


@pytest.fixture
def downloader(monkeypatch, tmp_path):
    settings = Settings(
        _env_file=None, api_key="test-key", data_dir=tmp_path,
        cdp_human_behavior_enabled=True, cdp_quick_mode=False,
    )
    monkeypatch.setattr(CDPDownloader, "_cdp_health_status", {})
    cdp = CDPDownloader(settings)
    page = MagicMock(
        goto=AsyncMock(), wait_for_selector=AsyncMock(side_effect=asyncio.TimeoutError),
        evaluate=AsyncMock(return_value=None), close=AsyncMock(),
    )
    page.is_closed.return_value = False
    session = AsyncMock()
    session.send.return_value = {"cookies": [
        {"domain": ".youtube.com", "name": "fake", "value": "synthetic", "path": "/"},
    ]}
    context = MagicMock(new_page=AsyncMock(return_value=page), new_cdp_session=AsyncMock(return_value=session))
    browser = MagicMock(contexts=[context])
    monkeypatch.setattr(cdp, "_get_browser", AsyncMock(return_value=(browser, "http://cdp.test:9222")))
    return cdp, page


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["success", "failure", "cancel"])
async def test_cookie_outlives_background_and_is_cleaned_after_subtitle(downloader, tmp_path, monkeypatch, outcome):
    cdp, page = downloader
    subtitle = SubtitleInfo("en", "https://example.test/subtitle", "vtt")
    reached_subtitle = asyncio.Event()
    cookie_paths = []

    async def extract(**kwargs):
        # 让真正的后台任务先执行已关闭页面的退出路径。
        page.is_closed.return_value = True
        (background,) = cdp._background_tasks
        await background
        return ExtractedInfo(None, [subtitle])

    async def fetch(**kwargs):
        cookie_file = kwargs["cookie_file"]
        cookie_paths.append(cookie_file)
        assert "fake\tsynthetic" in cookie_file.read_text(encoding="utf-8")
        reached_subtitle.set()
        if outcome == "cancel":
            await asyncio.Future()
        if outcome == "failure":
            raise RuntimeError("subtitle failed")
        path = tmp_path / "subtitle.vtt"
        path.write_text("WEBVTT", encoding="utf-8")
        return path

    monkeypatch.setattr(cdp._audio_downloader, "extract_video_info", extract)
    monkeypatch.setattr(cdp._audio_downloader, "download_subtitle", fetch)
    task = asyncio.create_task(cdp.download_resources(
        "https://example.test/video", "test", tmp_path, include_audio=False,
    ))
    if outcome == "cancel":
        await asyncio.wait_for(reached_subtitle.wait(), timeout=5)
        assert task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    elif outcome == "failure":
        with pytest.raises(RuntimeError, match="subtitle failed"):
            await task
    else:
        assert (await task).has_transcript is True

    (cookie_file,) = cookie_paths
    assert not cookie_file.exists()
    assert "fake\tsynthetic" in (tmp_path / "latest_cookies.txt").read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_concurrent_downloads_of_same_video_own_distinct_cookies(downloader, tmp_path, monkeypatch):
    cdp, _ = downloader
    cdp.settings.cdp_quick_mode = True
    paths = []
    both = asyncio.Event()

    async def extract(*, cookie_file, **kwargs):
        paths.append(cookie_file)
        if len(paths) == 2:
            both.set()
        await asyncio.wait_for(both.wait(), timeout=5)
        assert "fake\tsynthetic" in cookie_file.read_text(encoding="utf-8")
        return ExtractedInfo(None)

    monkeypatch.setattr(cdp._audio_downloader, "extract_video_info", extract)
    await asyncio.gather(*(cdp.download_resources(
        "https://example.test/video", "test", tmp_path, include_audio=False,
    ) for _ in range(2)))
    assert len(set(paths)) == 2
    assert all(not path.exists() for path in paths)


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["extract", "fallback"])
async def test_cancellation_waits_for_ytdlp_cookie_reader(downloader, tmp_path, monkeypatch, stage):
    cdp, _ = downloader
    cdp.settings.cdp_quick_mode = True
    cdp.settings.cdp_use_curl_cffi = False
    loop = asyncio.get_running_loop()
    entered = loop.create_future()
    release = threading.Event()
    consumed = []

    def read_cookie(_url, opts):
        cookie_file = Path(opts["cookiefile"])
        loop.call_soon_threadsafe(entered.set_result, cookie_file)
        assert release.wait(timeout=5)
        consumed.append(cookie_file.read_text(encoding="utf-8"))

    if stage == "extract":
        monkeypatch.setattr(cdp._audio_downloader, "_ytdlp_extract_info", read_cookie)
    else:
        monkeypatch.setattr(cdp._audio_downloader, "_ytdlp_extract_info", lambda *_: {
            "url": "https://example.test/audio", "ext": "webm",
        })
        monkeypatch.setattr(cdp._audio_downloader, "_ytdlp_download_sync", read_cookie)
    task = asyncio.create_task(cdp.download_resources(
        "https://example.test/video", "test", tmp_path, include_audio=stage == "fallback",
    ))
    cookie_file = await asyncio.wait_for(entered, timeout=5)
    try:
        for _ in range(2):
            assert task.cancel()
            await asyncio.sleep(0)
            assert cookie_file.exists()
    finally:
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task

    assert "fake\tsynthetic" in consumed[0]
    assert not cookie_file.exists()
