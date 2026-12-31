"""Multipart manual uploads and automatic metadata publication share real SQLite."""

import asyncio
import json
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from fastapi import FastAPI

from src.api import manual_upload_routes as routes
from src.config import get_settings
from src.db.models import FileType, VideoInfo
from src.downloaders.manager import DownloaderManager
from src.services.manual_upload_service import ManualUploadService

VIDEO_ID = "video000001"
VIDEO_URL = f"https://www.youtube.com/watch?v={VIDEO_ID}"


@pytest.fixture
async def stack(test_settings, test_db, file_service, monkeypatch):
    test_settings.manual_upload_enabled = True
    manager = DownloaderManager(test_settings, test_db)
    transcode = Mock(SUPPORTED_AUDIO_FORMATS={".m4a"}, SUPPORTED_VIDEO_FORMATS={".mp4"})

    async def transcode_fixture(input_file, output_dir, target_bitrate):
        output_file = output_dir / "fixture.m4a"
        output_file.write_bytes(input_file.read_bytes())
        return output_file

    transcode.transcode_to_m4a = AsyncMock(side_effect=transcode_fixture)
    service = ManualUploadService(test_db, file_service, transcode, manager, test_settings)
    observe_upload = AsyncMock(wraps=service.handle_upload)
    monkeypatch.setattr(service, "handle_upload", observe_upload)
    app = FastAPI()
    app.include_router(routes.router)
    app.dependency_overrides.update({get_settings: lambda: test_settings, routes.get_manual_upload_service: lambda: service})
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test",
            headers={"X-API-Key": test_settings.api_key},
        ) as client:
            yield client, service, manager, observe_upload
    finally:
        await manager.close()


@pytest.mark.asyncio
async def test_duration_zero_survives_multipart_and_late_automatic_refresh(stack, monkeypatch):
    client, service, manager, observe_upload = stack
    db = service.db
    await db.get_or_create_video_resource(VIDEO_ID)
    await db.update_video_resource(VIDEO_ID, VideoInfo(title="Cached title", duration=123), has_native_transcript=False)
    fetching, release = asyncio.Event(), asyncio.Event()

    async def fetch_metadata(url, video_id):
        assert (url, video_id) == (VIDEO_URL, VIDEO_ID)
        fetching.set()
        await release.wait()
        return {"title": "Refreshed title", "duration": 456, "live_broadcast_content": "none"}

    downloader = Mock(fetch_metadata=AsyncMock(side_effect=fetch_metadata))
    downloader.name = "fixture"
    monkeypatch.setattr(manager, "downloaders", [downloader])
    async with asyncio.timeout(5), asyncio.TaskGroup() as group:
        refresh = group.create_task(manager.get_metadata(VIDEO_URL, VIDEO_ID, priority="fixture", force_refresh=True))
        await fetching.wait()
        response = await client.post(
            "/api/v1/manual-upload", data={"video_url": VIDEO_URL, "duration": "0"},
            files={"file": ("user.mp4", b"upload fixture", "video/mp4")},
        )
        assert response.status_code == 200, response.text
        assert observe_upload.await_args.kwargs["manual_metadata"] == {"duration": 0}
        assert response.json()["video_info"]["duration"] == 0
        release.set()
    assert refresh.result()["duration"] == 456
    saved = await db.get_video_resource(VIDEO_ID)
    assert (saved.video_info.title, saved.video_info.duration) == ("Refreshed title", 0)
    assert saved.has_native_transcript is False
    audio = await db.get_file_by_video(VIDEO_ID, FileType.AUDIO)
    assert audio.upload_source == "manual"
    assert (service.file_service.data_dir / audio.filepath).read_bytes() == b"upload fixture"
    cursor = await db.execute("SELECT video_info FROM video_resources WHERE video_id = ?", (VIDEO_ID,))
    stored = json.loads((await cursor.fetchone())[0])
    assert (stored["duration"], stored["_manual_fields"]) == (0, ["duration"])
    listed, _ = await db.list_video_resources()
    assert "_manual_fields" not in listed[0]["video_info"]

    assert (await client.delete(f"/api/v1/manual-uploads/{VIDEO_ID}")).status_code == 200
    cursor = await db.execute("SELECT video_info FROM video_resources WHERE video_id = ?", (VIDEO_ID,))
    assert "_manual_fields" not in json.loads((await cursor.fetchone())[0])
    await db.update_video_resource(VIDEO_ID, VideoInfo(duration=789))
    assert (await db.get_video_resource(VIDEO_ID)).video_info.duration == 789


@pytest.mark.asyncio
async def test_file_registration_error_rolls_back_manual_metadata(stack, monkeypatch, tmp_path):
    client, service, _, _ = stack
    db = service.db
    await db.get_or_create_video_resource(VIDEO_ID)
    await db.update_video_resource(VIDEO_ID, VideoInfo(duration=123))
    source = tmp_path / "legacy.m4a"
    source.write_bytes(b"legacy")
    legacy = await service.file_service.create_file_record(VIDEO_ID, FileType.AUDIO, source, quality="128")
    create_file = db.create_file
    writes = []

    async def fail_after_insert(record, **kwargs):
        await create_file(record, **kwargs)
        writes.append(((await db.get_file(legacy.id)).is_superseded,
                       (await db.get_file_by_video(VIDEO_ID, FileType.AUDIO)).id == record.id))
        raise RuntimeError("file registration failed")

    monkeypatch.setattr(db, "create_file", fail_after_insert)
    response = await client.post(
        "/api/v1/manual-upload", data={"video_url": VIDEO_URL, "duration": "0"},
        files={"file": ("user.mp4", b"upload fixture", "video/mp4")},
    )
    assert response.status_code == 500
    assert writes == [(True, True)]
    assert (await db.get_video_resource(VIDEO_ID)).video_info.duration == 123
    active = await db.get_file_by_video(VIDEO_ID, FileType.AUDIO)
    assert active.id == legacy.id and not active.is_superseded
    assert [row.id for row in await db.get_files_by_video(VIDEO_ID)] == [legacy.id]
    assert list(service.settings.audio_dir.iterdir()) == [service.settings.data_dir / legacy.filepath]


@pytest.mark.asyncio
@pytest.mark.parametrize("source_kind, proof, status", [
    ("auto", None, 200),
    ("auto", "original_audio_locked", 409),
    ("auto", "single_audio_stream", 409),
    ("manual", None, 409),
])
async def test_manual_upload_conflict_status_uses_audio_proof(stack, tmp_path, source_kind, proof, status):
    client, service, _, _ = stack
    await service.db.get_or_create_video_resource(VIDEO_ID)
    await service.db.update_video_resource(VIDEO_ID, VideoInfo(title="Fixture"))
    source = tmp_path / "existing.m4a"
    source.write_bytes(b"existing")
    existing = await service.file_service.create_file_record(
        VIDEO_ID, FileType.AUDIO, source, quality="128", upload_source=source_kind, audio_decision_reason=proof,
    )
    response = await client.post(
        "/api/v1/manual-upload", data={"video_url": VIDEO_URL},
        files={"file": ("user.mp4", b"upload fixture", "video/mp4")},
    )
    assert response.status_code == status, response.text
    active = await service.db.get_file_by_video(VIDEO_ID, FileType.AUDIO)
    if status == 200:
        assert active.id != existing.id and active.upload_source == "manual"
        assert response.json()["files"]["audio"]["url"] == f"/api/v1/files/{active.id}.m4a"
    else:
        assert active.id == existing.id
