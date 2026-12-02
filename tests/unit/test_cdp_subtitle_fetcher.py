from unittest.mock import AsyncMock, patch

import httpx
import pytest

from src.db.models import ErrorCode
from src.downloaders.cdp.models import SubtitleInfo
from src.downloaders.cdp.subtitle_fetcher import convert_json3_to_srt, fetch_subtitle
from src.downloaders.exceptions import DownloaderError


@pytest.mark.parametrize(
    ("error", "expected_detail"),
    [
        (httpx.ReadTimeout(""), "ReadTimeout"),
        (httpx.ConnectTimeout(""), "ConnectTimeout"),
        (httpx.ConnectError("connection reset"), "ConnectError: connection reset"),
    ],
)
async def test_fetch_subtitle_preserves_exception_type(tmp_path, error, expected_detail):
    subtitle = SubtitleInfo(lang="en", url="https://example.test/captions", ext="vtt")
    get = AsyncMock(side_effect=error)
    with patch.object(httpx.AsyncClient, "get", get), pytest.raises(DownloaderError) as exc:
        await fetch_subtitle(subtitle, "video", tmp_path / "cookies.txt", tmp_path)

    get.assert_awaited_once_with(subtitle.url)
    assert exc.value.message == f"Subtitle download failed: {expected_detail}"
    assert exc.value.error_code == ErrorCode.NETWORK_ERROR
    assert exc.value.operation == "transcript"
    assert exc.value.__cause__ is error


def test_convert_json3_to_srt_logs_empty_exception_type(tmp_path):
    source = tmp_path / "video.en.json3"
    source.write_text("{}", encoding="utf-8")

    with (
        patch("json.load", side_effect=ValueError()),
        patch("src.downloaders.cdp.subtitle_fetcher.logger.error") as log_error,
    ):
        assert convert_json3_to_srt(source) is None

    log_error.assert_called_once_with("[subtitle] Failed to convert json3 to srt: ValueError")
    assert source.is_file()
