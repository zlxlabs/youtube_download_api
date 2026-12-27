"""Regression tests for yt-dlp errors at the downloader and fallback boundaries."""

from unittest.mock import AsyncMock, Mock, patch

import pytest
import yt_dlp
from yt_dlp.extractor.youtube import YoutubeIE

from src.config import Settings
from src.core.downloader import YouTubeDownloader
from src.db.models import ErrorCode, is_retryable_error
from src.downloaders.exceptions import DownloaderError
from src.downloaders.manager import DownloaderManager
from src.downloaders.models import DownloaderResult, VideoMetadata
from src.downloaders.tikhub_downloader import TikHubDownloader
from src.downloaders.ytdlp_downloader import YtdlpDownloader
from src.utils.logger import logger


VIDEO_ID = "sample12345"
VIDEO_URL = f"https://www.youtube.com/watch?v={VIDEO_ID}"
FORMAT_ERROR = (
    f"ERROR: [youtube] {VIDEO_ID}: Requested format is not available. "
    "Use --list-formats for a list of available formats"
)
UNCLASSIFIED = "ytdlp_error_unclassified: "


@pytest.fixture
def settings(tmp_path):
    return Settings(
        _env_file=None,
        api_key="test-key",
        data_dir=tmp_path,
        dry_run=False,
        downloader_priority="ytdlp,tikhub",
        metadata_priority="ytdlp,tikhub",
        transcript_only_priority="ytdlp,tikhub",
        audio_download_priority="ytdlp,tikhub",
        tikhub_api_key="test-tikhub-key",
        circuit_breaker_enabled=False,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "message,code,retryable,stop_fallback,http_status,unclassified",
    [
        (FORMAT_ERROR, ErrorCode.DOWNLOAD_FAILED, True, False, None, False),
        ("requested format not available", ErrorCode.DOWNLOAD_FAILED, True, False, None, False),
        ("ERROR: [youtube] fyP1j3yGOuk: This video is unavailable",
         ErrorCode.VIDEO_UNAVAILABLE, False, True, None, False),  # yt-dlp#17252
        ("Video unavailable", ErrorCode.VIDEO_UNAVAILABLE, False, True, None, False),
        # yt-dlp youtube/_video.py 'skip': 'This video is not available.'
        ("ERROR: [youtube] sample12345: This video is not available.",
         ErrorCode.VIDEO_UNAVAILABLE, False, True, None, False),
        ("This video has been removed for violating YouTube's policy on hate speech.",
         ErrorCode.VIDEO_UNAVAILABLE, False, True, None, False),  # _video.py fixture
        ("Private video", ErrorCode.VIDEO_PRIVATE, False, True, None, False),
        ("The uploader has not made this video available in your country",
         ErrorCode.VIDEO_REGION_BLOCKED, False, False, None, False),
        ("This video is not available in your country",
         ErrorCode.VIDEO_REGION_BLOCKED, False, False, None, False),
        ("ERROR: [youtube] y21nU0J5AqY: Video unavailable. This video contains content from SME, "
         "who has blocked it in your country on copyright grounds",
         ErrorCode.VIDEO_REGION_BLOCKED, False, False, None, False),  # yt-dlp#11067
        ("Sign in to confirm your age", ErrorCode.VIDEO_AGE_RESTRICTED, False, False, None, False),
        ("HTTP Error 403: Forbidden", ErrorCode.RATE_LIMITED, True, True, 403, False),
        ("HTTP Error 403", ErrorCode.RATE_LIMITED, True, True, 403, False),
        # playabilityStatus.reason == "Forbidden" is raised verbatim by the
        # youtube extractor (yt-dlp youtube/_video.py raise_no_formats(reason)).
        ("ERROR: [youtube] sample12345: Forbidden",
         ErrorCode.RATE_LIMITED, True, True, 403, False),
        ("Forbidden", ErrorCode.RATE_LIMITED, True, True, 403, False),
        ("HTTP Error 429: Too Many Requests", ErrorCode.RATE_LIMITED, True, False, 429, False),
        ("Invalid PO Token", ErrorCode.POT_TOKEN_FAILED, True, False, None, False),
        ('Invalid po_token configuration format. Expected "CLIENT.CONTEXT+PO_TOKEN", got "web"',
         ErrorCode.POT_TOKEN_FAILED, True, False, None, False),
        # Deliberate matcher probes, not upstream error messages.
        ("country\nblocked", ErrorCode.VIDEO_REGION_BLOCKED, False, False, None, False),
        ("countrywide blocked", ErrorCode.DOWNLOAD_FAILED, True, False, None, True),
        ("country unavailable", ErrorCode.DOWNLOAD_FAILED, True, False, None, True),
        ("unforbidden", ErrorCode.DOWNLOAD_FAILED, True, False, None, True),
        ("Invalid xpo_tokenx", ErrorCode.DOWNLOAD_FAILED, True, False, None, True),
        ("deno is not available", ErrorCode.DOWNLOAD_FAILED, True, False, None, True),
        ("Spotify embeds are not supported", ErrorCode.DOWNLOAD_FAILED, True, False, None, True),
        ("Passing cookies as a header is a potential security risk; "
         "they will be scoped to the domain of the downloaded urls. "
         "Please consider loading cookies from a file or browser instead.",
         ErrorCode.DOWNLOAD_FAILED, True, False, None, True),
        # Exercise the full exception payload and the warning's 200-character bound.
        (str(yt_dlp.utils.UnsupportedError(f"https://example.test/{'A' * 220}")),
         ErrorCode.DOWNLOAD_FAILED, True, False, None, True),
    ],
)
async def test_ytdlp_download_error_classification(
    settings, tmp_path, monkeypatch, message, code, retryable, stop_fallback, http_status,
    unclassified,
):
    original_init = yt_dlp.YoutubeDL.__init__

    def init_without_extractors(self, params=None, auto_init=True):
        original_init(self, params, auto_init=False)

    monkeypatch.setattr(yt_dlp.YoutubeDL, "__init__", init_without_extractors)
    monkeypatch.setattr(
        yt_dlp.YoutubeDL, "extract_info", Mock(side_effect=yt_dlp.utils.DownloadError(message))
    )
    warnings = []
    sink = logger.add(
        lambda entry: warnings.append(entry.record["message"]),
        level="WARNING",
        filter=lambda record: record["message"].startswith(UNCLASSIFIED),
    )
    try:
        with pytest.raises(DownloaderError) as caught:
            await YtdlpDownloader(settings).download_resources(
                VIDEO_URL, VIDEO_ID, tmp_path, include_audio=True, include_transcript=False,
            )
    finally:
        logger.remove(sink)

    error = caught.value
    assert error.error_code is code
    assert is_retryable_error(error.error_code) is retryable
    assert error.stop_fallback is stop_fallback
    assert error.http_status_code == http_status
    if code is ErrorCode.DOWNLOAD_FAILED:
        assert error.message == message
    assert warnings == ([UNCLASSIFIED + message[:200]] if unclassified else [])


@pytest.mark.asyncio
async def test_real_format_error_allows_tikhub_transcript_fallback(settings, tmp_path, monkeypatch):
    # No network: replace the YouTube response, but keep yt-dlp's own selection and
    # exception rendering. A video-only format cannot satisfy the audio selector.
    extract = Mock(return_value={
        "id": VIDEO_ID,
        "title": "Video-only fixture",
        "formats": [{
            "format_id": "137",
            "url": "https://example.test/video.mp4",
            "vcodec": "avc1",
            "acodec": "none",
        }],
    })
    monkeypatch.setattr(YoutubeIE, "extract", extract)
    manager = DownloaderManager(settings)
    monkeypatch.setattr(manager, "get_metadata", AsyncMock(return_value=None))
    result = DownloaderResult(
        success=True,
        downloader="tikhub",
        video_metadata=VideoMetadata(video_id=VIDEO_ID),
        transcript_path=tmp_path / "transcript.srt",
        has_transcript=True,
    )
    tikhub_download = AsyncMock(return_value=result)
    monkeypatch.setattr(TikHubDownloader, "download_resources", tikhub_download)

    with patch.object(
        YouTubeDownloader, "_map_ytdlp_error", wraps=YouTubeDownloader._map_ytdlp_error
    ) as classify:
        actual = await manager.download_with_fallback(
            VIDEO_URL, VIDEO_ID, tmp_path, include_audio=False, include_transcript=True,
        )

    extract.assert_called_once_with(VIDEO_URL)
    classify.assert_called_once()
    assert str(classify.call_args.args[0]) == FORMAT_ERROR
    tikhub_download.assert_awaited_once_with(
        video_url=VIDEO_URL, video_id=VIDEO_ID, output_dir=tmp_path,
        include_audio=False, include_transcript=True,
    )
    assert actual is result
