"""Exercise Google discovery and request execution without going to the network."""

import asyncio
import json
import socket
from urllib.parse import parse_qs, urlsplit

import httplib2
import pytest
from googleapiclient.http import DEFAULT_HTTP_TIMEOUT_SEC

from src.db.models import ErrorCode
from src.downloaders.exceptions import DownloaderError
from src.downloaders.manager import DownloaderManager
from src.downloaders.youtube_data_api_downloader import YoutubeDataApiDownloader


async def test_concurrent_metadata_execution_has_private_http_and_caches(
    test_db, test_settings, monkeypatch
):
    test_settings.youtube_data_api_key = "offline-api-key"
    test_settings.metadata_priority = "youtube_data_api"
    test_settings.downloader_priority = "youtube_data_api"
    test_settings.audio_download_priority = "youtube_data_api"
    test_settings.transcript_only_priority = "youtube_data_api"
    manager = DownloaderManager(test_settings, test_db)
    loop = asyncio.get_running_loop()
    both_executing, release = asyncio.Event(), asyncio.Event()
    requests, closed = [], []
    close = httplib2.Http.close

    def record(method, uri, transport):
        requests.append((method, uri, transport))
        if len(requests) == 2:
            both_executing.set()

    def request(self, uri, method="GET", **kwargs):
        video_id = parse_qs(urlsplit(uri).query)["id"][0]
        loop.call_soon_threadsafe(record, method, uri, self)
        asyncio.run_coroutine_threadsafe(release.wait(), loop).result(timeout=5)
        return httplib2.Response({"status": "200"}), json.dumps({
            "items": [{"snippet": {"title": video_id}}],
        }).encode()

    def close_transport(self):
        closed.append(self)
        close(self)

    monkeypatch.setattr(httplib2.Http, "request", request)
    monkeypatch.setattr(httplib2.Http, "close", close_transport)
    video_ids = ("video000001", "video000002")
    try:
        async with asyncio.TaskGroup() as group:
            first, second = [group.create_task(manager.get_metadata(
                f"https://www.youtube.com/watch?v={video_id}", video_id,
            )) for video_id in video_ids]
            try:
                await asyncio.wait_for(both_executing.wait(), timeout=5)
            finally:
                release.set()

        assert [first.result()["title"], second.result()["title"]] == list(video_ids)
        (_, _, first_http), (_, _, second_http) = requests
        assert first_http is not second_http
        assert closed.count(first_http) == closed.count(second_http) == 1
        observed_ids = set()
        default_timeout = socket.getdefaulttimeout()
        for method, uri, http in requests:
            endpoint = urlsplit(uri)
            assert (method, endpoint.scheme, endpoint.path) == ("GET", "https", "/youtube/v3/videos")
            params = parse_qs(endpoint.query)
            assert params["key"] == [test_settings.youtube_data_api_key]
            assert params["part"] == ["snippet,contentDetails,statistics"]
            observed_ids.update(params["id"])
            assert http.timeout == (default_timeout if default_timeout is not None else DEFAULT_HTTP_TIMEOUT_SEC)
        assert observed_ids == set(video_ids)
        for video_id in video_ids:
            cached = await manager.get_metadata(f"https://www.youtube.com/watch?v={video_id}", video_id)
            assert cached["title"] == video_id
        assert len(requests) == 2
    finally:
        await manager.close()


async def test_socket_timeout_remains_a_network_error_and_closes_transport(test_settings, monkeypatch):
    test_settings.youtube_data_api_key = "offline-api-key"
    downloader = YoutubeDataApiDownloader(test_settings)
    timeout = socket.timeout("timed out")
    used, closed = [], []
    close = httplib2.Http.close

    def request(self, *args, **kwargs):
        used.append(self)
        raise timeout

    def close_transport(self):
        closed.append(self)
        close(self)

    monkeypatch.setattr(httplib2.Http, "request", request)
    monkeypatch.setattr(httplib2.Http, "close", close_transport)
    with pytest.raises(DownloaderError) as raised:
        await downloader.fetch_metadata("https://www.youtube.com/watch?v=video000001", "video000001")
    assert raised.value.error_code == ErrorCode.NETWORK_ERROR
    assert raised.value.__cause__ is timeout
    (request_http,) = used
    assert closed.count(request_http) == 1
