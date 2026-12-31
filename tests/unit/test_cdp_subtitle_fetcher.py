from unittest.mock import AsyncMock, patch

import anyio
import httpcore
import httpx
import pytest

from src.db.models import ErrorCode
from src.downloaders.cdp.subtitle_fetcher import (
    convert_json3_to_srt,
    describe_exception,
    fetch_subtitle,
)
from src.downloaders.exceptions import DownloaderError
from src.services.subtitle_policy import SubtitleTrack


@pytest.mark.parametrize(
    ("error", "expected_detail"),
    [
        (httpx.ReadTimeout(""), "ReadTimeout"),
        (httpx.ConnectTimeout(""), "ConnectTimeout"),
        (httpx.ConnectError("connection reset"), "ConnectError: connection reset"),
    ],
)
async def test_fetch_subtitle_preserves_exception_type(tmp_path, error, expected_detail):
    subtitle = SubtitleTrack(lang="en", url="https://example.test/captions", ext="vtt")
    get = AsyncMock(side_effect=error)
    with patch.object(httpx.AsyncClient, "get", get), pytest.raises(DownloaderError) as exc:
        await fetch_subtitle(subtitle, "video", tmp_path / "cookies.txt", tmp_path)

    get.assert_awaited_once_with(subtitle.url)
    assert exc.value.message == f"Subtitle download failed: {expected_detail}"
    assert exc.value.error_code == ErrorCode.NETWORK_ERROR
    assert exc.value.operation == "transcript"
    assert exc.value.__cause__ is error


async def test_fetch_subtitle_configures_connection_retries(tmp_path, monkeypatch):
    """生产故障在连接建立阶段，重试必须落在 transport 上而不是重打整个请求。"""
    subtitle = SubtitleTrack(lang="en", url="https://example.test/captions", ext="vtt")
    real_transport = httpx.AsyncHTTPTransport
    transports = []

    def recording_transport(*args, **kwargs):
        transport = real_transport(*args, **kwargs)
        transports.append(transport)
        return transport

    monkeypatch.setattr(httpx, "AsyncHTTPTransport", recording_transport)
    get = AsyncMock(return_value=httpx.Response(200, content=b"WEBVTT\n"))
    with patch.object(httpx.AsyncClient, "get", get):
        path = await fetch_subtitle(subtitle, "video", tmp_path / "cookies.txt", tmp_path)

    assert len(transports) == 1
    transport = transports[0]
    assert type(transport) is real_transport
    assert transport._pool._retries == 2
    assert path.read_bytes() == b"WEBVTT\n"


def test_describe_exception_expands_production_cause_chain():
    """透明代理在 TLS 握手关连接：httpx 只留空消息 ConnectError，根因在 cause 链里。"""
    try:
        try:
            raise anyio.EndOfStream()
        except anyio.EndOfStream as inner:
            raise httpcore.ConnectError(inner) from inner
    except httpcore.ConnectError as core_error:
        error = httpx.ConnectError(str(core_error))
        error.__cause__ = core_error

    assert error.args == ("",)
    assert describe_exception(error) == "ConnectError <- EndOfStream"

    # raise ... from None 显式抑制的 context 不得被当成底层原因展开
    try:
        try:
            raise ValueError("expected, not the cause")
        except ValueError:
            raise httpx.ConnectError("") from None
    except httpx.ConnectError as suppressed:
        assert suppressed.__suppress_context__ is True
        assert describe_exception(suppressed) == "ConnectError"


def test_describe_exception_includes_cause_message():
    error = httpx.ConnectError("")
    error.__cause__ = ValueError("inner detail")

    assert describe_exception(error) == "ConnectError <- ValueError: inner detail"


def test_describe_exception_stops_on_cause_cycle():
    first = httpx.ConnectError("")
    second = ValueError("second")
    first.__cause__ = second
    second.__cause__ = first

    assert describe_exception(first) == "ConnectError <- ValueError: second"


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
