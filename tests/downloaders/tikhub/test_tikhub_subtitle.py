"""手动验证 TikHub web_v2 字幕目录以及按语言下载 SRT（会计费）。"""

import os
from pathlib import Path

import httpx
import pytest

from src.config import Settings
from src.services.tikhub_service import TikHubService, request_web_v2

pytestmark = pytest.mark.requires_external
VIDEO_ID = "dQw4w9WgXcQ"


async def test_subtitle_download(tmp_path: Path):
    api_key = os.environ.get("TIKHUB_API_KEY")
    if not api_key:
        pytest.skip("TIKHUB_API_KEY 未配置")

    async with httpx.AsyncClient(timeout=30.0) as client:
        directory = await request_web_v2(client, api_key, "get_video_captions", {"video_id": VIDEO_ID})
    tracks = directory["captions"]
    assert tracks, "应选择含字幕的视频运行此探针"
    language = tracks[0]["language_code"]

    service = TikHubService(Settings(api_key="test-key", tikhub_api_key=api_key))
    output = tmp_path / f"{VIDEO_ID}.srt"
    await service.fetch_subtitle(VIDEO_ID, language, output)
    assert "-->" in output.read_text(encoding="utf-8")
