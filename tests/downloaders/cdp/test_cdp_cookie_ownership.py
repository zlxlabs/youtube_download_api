"""临时 Cookie 必须活到最后一个主流程消费者结束。"""

import asyncio
import json
import threading
from copy import deepcopy
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
import yt_dlp

from src.config import Settings
from src.core.worker import DownloadWorker
from src.db.models import Task, TaskStatus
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
@pytest.mark.parametrize("case, expected, format_id", [
    ("single", "single_audio_stream", "140"),
    ("original", "original_audio_locked", "251"),
    ("manifest-proof", "original_audio_locked", "251"),
    ("reextracted", None, "140"),
])
async def test_cdp_audio_proof_reaches_worker_cache(
    downloader, tmp_path, monkeypatch, test_db, file_service, case, expected, format_id,
):
    cdp, _ = downloader
    cdp.settings.cdp_quick_mode = True
    cdp.settings.cdp_use_curl_cffi = case != "reextracted"
    cdp.settings.cdp_enable_multipart = False
    cdp.settings.cdp_transcode_to_m4a = False
    rows = json.loads((Path(__file__).parents[2] / "fixtures/youtube_single_track_audio_formats.json").read_text())
    original = rows[-1] | {"url": rows[-1]["url"] + "&xtags=acont%3Doriginal%3Alang%3Dzh"}
    dub = rows[1] | {"url": rows[1]["url"] + "&acont=dubbed-auto&lang=en", "language_preference": 10}
    formats = rows if case == "single" else [dub, original]
    if case == "manifest-proof":
        original = rows[-1] | {"audioTrack": {"id": "zh.main"}, "abr": 48}
        manifest = original | {"url": "https://example.test/audio.mpd", "format_id": "manifest",
                               "protocol": "https", "audioIsDefault": True, "abr": 128}
        formats = [manifest, dub, original]
    selected = original if case in {"original", "manifest-proof"} else rows[1]
    fetched = []

    class OfflineYoutubeDL(yt_dlp.YoutubeDL):
        def extract_info(self, url, download=True):
            catalog = [rows[1] | {"language": "es"}, rows[-1] | {"language": "fr"}] if download else formats
            return self.process_video_result({"id": "video000001", "title": "Fixture", "formats": deepcopy(catalog)},
                                             download=download)

        def process_info(self, info):
            fetched.append(info["format_id"])
            Path(self.prepare_filename(info)).write_bytes(info["url"].encode())

    async def download_url(*, url, target_path, **kwargs):
        assert url == selected["url"]
        fetched.append(selected["format_id"])
        target_path.write_bytes(url.encode())
        return True

    monkeypatch.setattr(yt_dlp, "YoutubeDL", OfflineYoutubeDL)
    monkeypatch.setattr(cdp._audio_downloader, "_download_with_curl_cffi", download_url)
    manager = MagicMock(download_with_fallback=AsyncMock(wraps=cdp.download_resources))
    worker = DownloadWorker(test_db, cdp.settings, MagicMock(), file_service, MagicMock(),
                            MagicMock(), downloader_manager=manager)
    tasks = [Task(id=str(i), video_id="video000001", video_url="https://example.test/video", status=TaskStatus.PENDING,
                  include_audio=True, include_transcript=False) for i in range(2)]
    first, second = [await worker._execute_task(task) for task in tasks]
    active = await test_db.get_file(second["audio_file_id"])
    assert active.decision_reason == expected
    assert second["reused_audio"] is (expected is not None)
    assert (first["audio_file_id"] == active.id) is (expected is not None)
    assert fetched == [format_id] * (1 if expected else 2)
    assert (file_service.data_dir / active.filepath).read_bytes() == selected["url"].encode()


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
