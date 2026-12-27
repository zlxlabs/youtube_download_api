"""Google API requests execute concurrently with isolated, closed transports."""

import asyncio
import socket
from urllib.parse import parse_qs, urlsplit

import httplib2
from googleapiclient.http import DEFAULT_HTTP_TIMEOUT_SEC, HttpRequest

from src.downloaders.manager import DownloaderManager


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

    def record(video_id, key, transport):
        requests.append((video_id, key, transport))
        if len(requests) == 2:
            both_executing.set()

    def execute(self, http=None, num_retries=0):
        params = parse_qs(urlsplit(self.uri).query)
        video_id = params["id"][0]
        transport = self.http if http is None else http
        loop.call_soon_threadsafe(record, video_id, params["key"][0], transport)
        asyncio.run_coroutine_threadsafe(release.wait(), loop).result(timeout=5)
        return {"items": [{"snippet": {"title": video_id}}]}

    def close_transport(self):
        closed.append(self)
        close(self)

    monkeypatch.setattr(HttpRequest, "execute", execute)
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
        assert {video_id for video_id, _, _ in requests} == set(video_ids)
        (_, _, first_http), (_, _, second_http) = requests
        assert first_http is not second_http
        assert closed.count(first_http) == closed.count(second_http) == 1
        for _, key, http in requests:
            default_timeout = socket.getdefaulttimeout()
            assert key == test_settings.youtube_data_api_key
            assert http.timeout == (default_timeout if default_timeout is not None else DEFAULT_HTTP_TIMEOUT_SEC)
        for video_id in video_ids:
            cached = await manager.get_metadata(f"https://www.youtube.com/watch?v={video_id}", video_id)
            assert cached["title"] == video_id
        assert len(requests) == 2
    finally:
        await manager.close()
