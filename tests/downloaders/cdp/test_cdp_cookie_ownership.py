"""临时 Cookie 必须活到最后一个主流程消费者结束。"""

import asyncio
import threading
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
import yt_dlp

from src.config import Settings
from src.downloaders.cdp.downloader import CDPDownloader
from src.downloaders.cdp.models import ExtractedInfo
from src.services.subtitle_policy import SubtitleTrack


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
    subtitle = SubtitleTrack("en", "https://example.test/subtitle", "vtt")
    reached_subtitle = asyncio.Event()
    cookie_paths = []

    async def extract(**kwargs):
        # 让真正的后台任务先执行已关闭页面的退出路径。
        page.is_closed.return_value = True
        (background,) = cdp._background_tasks
        await background
        return ExtractedInfo(None, [subtitle], audio_language="en")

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
@pytest.mark.parametrize("manual", [False, True])
@pytest.mark.parametrize("original_marker", ["url", "preference"])
async def test_cdp_never_fetches_retranslated_captions(
    downloader, tmp_path, monkeypatch, manual, original_marker,
):
    cdp, _ = downloader
    cdp.settings.cdp_quick_mode = True
    original = "https://example.test/original"
    dub = "https://example.test/dub"
    if original_marker == "url":
        original += "?acont=original"
        dub += "?acont=dubbed-auto"
    caption = "https://example.test/captions?lang=zh-Hans"
    common = {"vcodec": "none", "acodec": "mp4a.40.2", "ext": "m4a"}
    info = {
        "id": "video", "title": "普通话访谈", "language": "en",
        "formats": [
            {**common, "format_id": "dub", "language": "en", "abr": 256,
             "language_preference": 5, "url": dub},
            {**common, "format_id": "original", "language": "cmn", "abr": 96,
             "language_preference": 10, "url": original},
        ],
        "automatic_captions": {
            "en-orig": [{"url": "https://example.test/captions?lang=en"}],
            "zh-Hans": [{"url": "https://example.test/captions?lang=en&tlang=zh-Hans"}],
        },
        "subtitles": {"zh-Hans": [
            {"url": "https://example.test/translated?lang=zh-Hans", "ext": "json3", "isTranslated": True},
            {"url": caption, "ext": "vtt"},
        ]} if manual else {},
    }

    def extract(_url, opts):
        with yt_dlp.YoutubeDL(opts) as ydl:
            return ydl.process_ie_result(info, download=False)

    download_subtitle = AsyncMock(return_value=tmp_path / "captions.vtt")
    monkeypatch.setattr(cdp._audio_downloader, "_ytdlp_extract_info", extract)
    monkeypatch.setattr(cdp._audio_downloader, "download_subtitle", download_subtitle)
    result = await cdp.download_resources("https://example.test/video", "video", tmp_path, include_audio=False)
    assert result.video_metadata.audio_language == "cmn"
    assert result.has_transcript is manual
    # A non-empty catalog refused by policy is not an empty catalog.
    assert result.transcript_rejected_by_policy is (not manual)
    if manual:
        assert download_subtitle.await_args.kwargs["subtitle"].url == caption
        assert result.subtitle_provenance.language == "zh-Hans"
        assert result.subtitle_provenance.is_auto is False
    else:
        download_subtitle.assert_not_awaited()
        assert result.subtitle_provenance is None


@pytest.mark.asyncio
@pytest.mark.parametrize(("captions", "expected_refused"), [
    ({"subtitles": {"und": [{"url": "https://example.test/captions?lang=und", "ext": "vtt"}]}}, True),
    ({"subtitles": {"live_chat": [{"url": "https://example.test/chat", "ext": "json3"}]}}, False),
])
async def test_cdp_refuses_unclassifiable_catalog_but_not_chat_tracks(
    downloader, tmp_path, monkeypatch, captions, expected_refused,
):
    cdp, _ = downloader
    cdp.settings.cdp_quick_mode = True
    common = {"vcodec": "none", "acodec": "mp4a.40.2", "ext": "m4a"}
    info = {
        "id": "video", "title": "An English interview", "language": "en",
        "formats": [{**common, "format_id": "original", "language": "en", "abr": 96,
                     "language_preference": 10, "url": "https://example.test/original"}],
        **captions,
    }

    def extract(_url, opts):
        with yt_dlp.YoutubeDL(opts) as ydl:
            return ydl.process_ie_result(info, download=False)

    download_subtitle = AsyncMock(return_value=tmp_path / "captions.vtt")
    monkeypatch.setattr(cdp._audio_downloader, "_ytdlp_extract_info", extract)
    monkeypatch.setattr(cdp._audio_downloader, "download_subtitle", download_subtitle)
    result = await cdp.download_resources("https://example.test/video", "video", tmp_path, include_audio=False)
    assert result.has_transcript is False
    assert result.transcript_rejected_by_policy is expected_refused
    download_subtitle.assert_not_awaited()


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
