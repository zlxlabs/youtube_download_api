"""SQLite transaction ownership and atomic manual publication regressions."""

import asyncio
import io
import json
import sqlite3
from dataclasses import replace
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import UploadFile

from src.db.models import FileRecord, FileType, VideoInfo
from src.downloaders.manager import DownloaderManager
from src.services.manual_upload_service import (
    InvalidFileFormatError,
    ManualUploadError,
    ManualUploadService,
)
from src.services.transcode_service import TranscodeError

VIDEO = "video000123"


def audio_record():
    return FileRecord("first", VIDEO, FileType.AUDIO, "audio.m4a", "audio.m4a")


async def test_conflicting_audio_writer_cannot_enter_uncommitted_transaction(test_db):
    await test_db.get_or_create_video_resource(VIDEO)
    written, competing, release = (asyncio.Event() for _ in range(3))
    audio = audio_record()

    async def owner():
        async with test_db.transaction():
            await test_db.create_file(audio)
            written.set()
            await release.wait()

    async def contender():
        competing.set()
        with pytest.raises(sqlite3.IntegrityError, match="UNIQUE constraint"):
            async with test_db.transaction():
                entered_after_release = release.is_set()
                await test_db.create_file(replace(audio, id="second", quality="320"))
        return entered_after_release

    async with asyncio.timeout(5), asyncio.TaskGroup() as group:
        group.create_task(owner())
        await written.wait()
        competitor = group.create_task(contender())
        await competing.wait()
        release.set()

    assert competitor.result() is True
    assert [row.id for row in await test_db.get_files_by_video(VIDEO)] == [audio.id]


async def test_cancellation_rolls_back_first_delete_before_next_writer(test_db, monkeypatch):
    await test_db.get_or_create_video_resource(VIDEO)
    audio = audio_record()
    await test_db.create_file(audio)
    deleted, release = asyncio.Event(), asyncio.Event()
    execute = test_db.execute

    async def pause_after_delete(sql, params=()):
        cursor = await execute(sql, params)
        if sql == "DELETE FROM files WHERE video_id = ?":
            deleted.set()
            await release.wait()
        return cursor

    monkeypatch.setattr(test_db, "execute", pause_after_delete)
    async with asyncio.timeout(5), asyncio.TaskGroup() as group:
        deletion = group.create_task(test_db.delete_video_resource(VIDEO))
        await deleted.wait()
        deletion.cancel()
        with pytest.raises(asyncio.CancelledError):
            await deletion
        await test_db.update_video_resource(VIDEO, video_info=VideoInfo(title="next writer"))

    assert await test_db.get_file(audio.id) is not None
    resource = await test_db.get_video_resource(VIDEO)
    assert resource.video_info.title == "next writer"


@pytest.mark.parametrize(("filename", "content", "error", "message", "shared"), [
    ("upload.mp4", b"", ManualUploadError, "empty", True),
    ("upload.exe", b"audio", InvalidFileFormatError, "Unsupported", True),
    ("upload.mp4", b"audio", ManualUploadError, "cannot transcode", True),
    ("upload.mp4", b"audio", sqlite3.IntegrityError, "publication rejected", True),
    ("upload.mp4", b"audio", None, None, True),
    ("upload.mp4", b"audio", None, None, False),
], ids=["empty", "format", "transcode", "publication", "success", "new-parent"])
async def test_only_published_manual_audio_updates_shared_metadata(
    test_db, test_settings, file_service, filename, content, error, message, shared
):
    await test_db.execute("PRAGMA foreign_keys=ON")
    pragma = await test_db.execute("PRAGMA foreign_keys")
    assert (await pragma.fetchone())[0] == 1
    if shared:
        await test_db.get_or_create_video_resource(VIDEO)
        await test_db.update_video_resource(VIDEO, video_info=VideoInfo(title="Shared", author="Original"))
    if error is sqlite3.IntegrityError:
        async with test_db.transaction() as conn:
            await conn.execute("""
                CREATE TRIGGER reject_audio BEFORE INSERT ON files
                BEGIN SELECT RAISE(ABORT, 'publication rejected'); END
            """)

    async def transcode(*, input_file, output_dir, target_bitrate):
        if message == "cannot transcode":
            raise TranscodeError(message)
        output = output_dir / "converted.m4a"
        output.write_bytes(input_file.read_bytes())
        return output

    converter = Mock(is_supported_format=Mock(return_value=True), transcode_to_m4a=AsyncMock(side_effect=transcode))
    manager = Mock(get_metadata=AsyncMock(return_value=None))
    service = ManualUploadService(test_db, file_service, converter, manager, test_settings)
    upload = UploadFile(io.BytesIO(content), filename=filename, size=len(content))
    args = (f"https://www.youtube.com/watch?v={VIDEO}", upload, {"title": "Manual", "author": "Uploader"})
    if error:
        with pytest.raises(error, match=message):
            await service.handle_upload(*args)
    else:
        result = await service.handle_upload(*args)
        assert (test_settings.data_dir / result["audio_file"].filepath).read_bytes() == content

    video = await test_db.get_video_resource(VIDEO)
    assert (video.video_info.title, video.video_info.author) == (
        ("Shared", "Original") if error else ("Manual", "Uploader")
    )
    files = await test_db.get_files_by_video(VIDEO)
    assert [file.upload_source for file in files] == ([] if error else ["manual"])


@pytest.mark.parametrize("manual_author", ["Uploader", None])
async def test_inflight_automatic_metadata_cannot_overwrite_manual_publication(
    test_db, test_settings, file_service, monkeypatch, manual_author
):
    await test_db.get_or_create_video_resource(VIDEO)
    await test_db.update_video_resource(VIDEO, video_info=VideoInfo(title="Cached", duration=10))
    fetching, finish_fetch = asyncio.Event(), asyncio.Event()
    video_url = f"https://www.youtube.com/watch?v={VIDEO}"

    async def fetch_metadata(video_url, video_id):
        assert video_id == VIDEO
        fetching.set()
        await finish_fetch.wait()
        return {"title": "From network", "author": "Channel", "duration": 32, "live_broadcast_content": "none"}

    async def transcode(*, input_file, output_dir, target_bitrate):
        output = output_dir / "converted.m4a"
        output.write_bytes(input_file.read_bytes())
        return output

    downloader = Mock(fetch_metadata=AsyncMock(side_effect=fetch_metadata), close=AsyncMock())
    downloader.name = "offline"
    test_settings.metadata_priority = "offline"
    monkeypatch.setattr(DownloaderManager, "_init_downloaders", lambda self: [downloader])
    manager = DownloaderManager(test_settings, test_db)
    converter = Mock(is_supported_format=Mock(return_value=True), transcode_to_m4a=AsyncMock(side_effect=transcode))
    service = ManualUploadService(test_db, file_service, converter, manager, test_settings)
    upload = UploadFile(io.BytesIO(b"audio"), filename="manual.mp4", size=5)
    try:
        async with asyncio.timeout(5), asyncio.TaskGroup() as group:
            refresh = group.create_task(manager.get_metadata(video_url, VIDEO, force_refresh=True))
            await fetching.wait()
            await service.handle_upload(video_url, upload, {"title": "Manual", "author": manual_author})
            published = await test_db.get_file_by_video(VIDEO, FileType.AUDIO)
            assert published.upload_source == "manual"
            finish_fetch.set()
        assert refresh.result()["title"] == "From network"

        stored = (await test_db.get_video_resource(VIDEO)).video_info
        assert (stored.title, stored.author) == ("Manual", manual_author or "Channel")
        assert (stored.duration, stored.live_broadcast_content) == (32, "none")
    finally:
        await manager.close()


async def test_only_typed_manual_fields_survive_later_automatic_refresh(
    test_db, test_settings, file_service, monkeypatch
):
    await test_db.get_or_create_video_resource(VIDEO)
    await test_db.update_video_resource(VIDEO, video_info=VideoInfo(title="Cached", duration=10))
    monkeypatch.setattr(DownloaderManager, "_init_downloaders", lambda self: [])
    manager = DownloaderManager(test_settings, test_db)
    converter = Mock(
        is_supported_format=Mock(return_value=True),
        transcode_to_m4a=AsyncMock(side_effect=lambda *, input_file, output_dir, target_bitrate: (
            _copy(input_file, output_dir)
        )),
    )
    service = ManualUploadService(test_db, file_service, converter, manager, test_settings)
    video_url = f"https://www.youtube.com/watch?v={VIDEO}"
    # The user typed only a description; title and author come from the automatic fetch.
    upload = UploadFile(io.BytesIO(b"audio"), filename="manual.mp4", size=5)
    await service.handle_upload(video_url, upload, {"description": "Typed by user", "author": ""})

    stored = json.loads((await _raw_info(test_db, VIDEO))["video_info"])
    assert (stored["_manual_fields"], stored["description"]) == (["description"], "Typed by user")
    assert stored["title"]  # fetched automatically at upload time

    # A later automatic result refreshes everything except the typed field.
    await test_db.update_video_resource(
        VIDEO, video_info=VideoInfo(title="Network title", author="Channel", description="Network",
                                    duration=32, live_broadcast_content="none")
    )
    video = await test_db.get_video_resource(VIDEO)
    assert (video.video_info.title, video.video_info.author) == ("Network title", "Channel")
    assert (video.video_info.description, video.video_info.duration) == ("Typed by user", 32)
    assert (video.video_info.live_broadcast_content, video.video_info.thumbnail) == ("none", None)
    stored = json.loads((await _raw_info(test_db, VIDEO))["video_info"])
    assert stored["_manual_fields"] == ["description"]
    # The internal key never leaks into the model or its serialized form.
    assert "_manual_fields" not in video.video_info.to_dict()
    assert "_manual_fields" not in VideoInfo.from_dict(stored).to_dict()
    assert service._typed_fields(None) == [] and service._typed_fields({"title": ""}) == []
    assert service._typed_fields({"view_count": 0, "author": "x"}) == ["author", "view_count"]
    await manager.close()


async def test_zero_valued_manual_fields_survive_and_marking_is_replaced(test_db):
    await test_db.get_or_create_video_resource(VIDEO)
    await test_db.create_file(FileRecord(
        "manual-audio", VIDEO, FileType.AUDIO, "manual.m4a", "manual.m4a",
        upload_source="manual",
    ))
    await test_db.update_video_resource(
        VIDEO, video_info=VideoInfo(title="Old", author="Kept"),
        manual_fields=["author"],
    )
    await test_db.update_video_resource(
        VIDEO,
        video_info=VideoInfo(title="Manual", author="Kept", duration=0, view_count=0),
        manual_fields=["duration", "title", "view_count", "duration", "not_a_field"],
    )
    stored = json.loads((await _raw_info(test_db, VIDEO))["video_info"])
    assert stored["_manual_fields"] == ["duration", "title", "view_count"]

    await test_db.update_video_resource(
        VIDEO,
        video_info=VideoInfo(
            title="Net", author="Net author", duration=99, view_count=5, description="desc",
        ),
    )
    stored = json.loads((await _raw_info(test_db, VIDEO))["video_info"])
    assert (stored["title"], stored["author"]) == ("Manual", "Net author")
    assert (stored["duration"], stored["view_count"]) == (0, 0)
    assert stored["description"] == "desc"
    assert stored["_manual_fields"] == ["duration", "title", "view_count"]


async def test_legacy_manual_audio_freezes_only_existing_identity_fields(test_db):
    await test_db.get_or_create_video_resource(VIDEO)
    await test_db.update_video_resource(
        VIDEO, video_info=VideoInfo(title="Legacy", author="", description="Old"),
    )
    stored = json.loads((await _raw_info(test_db, VIDEO))["video_info"])
    assert "_manual_fields" not in stored
    await test_db.create_file(FileRecord(
        "manual-legacy", VIDEO, FileType.AUDIO, "manual.m4a", "manual.m4a",
        upload_source="manual",
    ))
    await test_db.update_video_resource(
        VIDEO, video_info=VideoInfo(title="Net", author="Channel", description="New"),
    )
    stored = json.loads((await _raw_info(test_db, VIDEO))["video_info"])
    assert (stored["title"], stored["author"], stored["description"]) == (
        "Legacy", "Channel", "New"
    )
    assert stored["_manual_fields"] == ["title"]


async def test_manual_audio_without_previous_metadata_marks_empty_fields(test_db):
    await test_db.get_or_create_video_resource(VIDEO)
    await test_db.create_file(FileRecord(
        "manual-audio", VIDEO, FileType.AUDIO, "manual.m4a", "manual.m4a",
        upload_source="manual",
    ))
    await test_db.update_video_resource(VIDEO, video_info=VideoInfo(title="First"))
    stored = json.loads((await _raw_info(test_db, VIDEO))["video_info"])
    assert (stored["title"], stored["_manual_fields"]) == ("First", [])
    await test_db.update_video_resource(
        VIDEO, video_info=VideoInfo(title="Second", description="d")
    )
    stored = json.loads((await _raw_info(test_db, VIDEO))["video_info"])
    assert (stored["title"], stored["description"], stored["_manual_fields"]) == (
        "Second", "d", []
    )


async def test_delete_manual_audio_strips_marking_and_list_hides_it(test_db):
    await test_db.get_or_create_video_resource(VIDEO)
    await test_db.update_video_resource(
        VIDEO, video_info=VideoInfo(title="Manual", author="Typed"),
        manual_fields=["title"],
    )
    audio = FileRecord(
        "manual-audio", VIDEO, FileType.AUDIO, "manual.m4a", "manual.m4a",
        upload_source="manual",
    )
    transcript = FileRecord(
        "auto-transcript", VIDEO, FileType.TRANSCRIPT, "t.srt", "t.srt",
        upload_source="auto",
    )
    await test_db.create_file(audio)
    await test_db.create_file(transcript)

    resources, _ = await test_db.list_video_resources()
    assert len(resources) == 1
    assert "_manual_fields" not in resources[0]["video_info"]

    await test_db.delete_file(transcript.id)
    assert "_manual_fields" in json.loads((await _raw_info(test_db, VIDEO))["video_info"])

    await test_db.delete_file(audio.id)
    stored = json.loads((await _raw_info(test_db, VIDEO))["video_info"])
    assert "_manual_fields" not in stored
    await test_db.update_video_resource(
        VIDEO, video_info=VideoInfo(title="Net", author="Net author")
    )
    video = await test_db.get_video_resource(VIDEO)
    assert (video.video_info.title, video.video_info.author) == ("Net", "Net author")


async def test_manual_publish_with_cached_metadata_writes_explicit_empty_marking(
    test_db, test_settings, file_service, monkeypatch
):
    await test_db.get_or_create_video_resource(VIDEO)
    await test_db.update_video_resource(
        VIDEO, video_info=VideoInfo(title="Cached", author="Channel")
    )
    monkeypatch.setattr(DownloaderManager, "_init_downloaders", lambda self: [])
    manager = DownloaderManager(test_settings, test_db)
    converter = Mock(
        is_supported_format=Mock(return_value=True),
        transcode_to_m4a=AsyncMock(side_effect=lambda *, input_file, output_dir, target_bitrate: (
            _copy(input_file, output_dir)
        )),
    )
    service = ManualUploadService(test_db, file_service, converter, manager, test_settings)
    upload = UploadFile(io.BytesIO(b"audio"), filename="manual.mp4", size=5)
    await service.handle_upload(f"https://www.youtube.com/watch?v={VIDEO}", upload, None)

    stored = json.loads((await _raw_info(test_db, VIDEO))["video_info"])
    assert stored["_manual_fields"] == []
    await test_db.update_video_resource(
        VIDEO, video_info=VideoInfo(title="Fresh", author="New Channel", duration=12)
    )
    video = await test_db.get_video_resource(VIDEO)
    assert (video.video_info.title, video.video_info.author, video.video_info.duration) == (
        "Fresh", "New Channel", 12
    )
    stored = json.loads((await _raw_info(test_db, VIDEO))["video_info"])
    assert stored["_manual_fields"] == []
    await manager.close()


def _copy(input_file, output_dir):
    output = output_dir / "converted.m4a"
    output.write_bytes(input_file.read_bytes())
    return output


async def _raw_info(db, video_id):
    cursor = await db.execute("SELECT video_info FROM video_resources WHERE video_id = ?", (video_id,))
    row = await cursor.fetchone()
    return {"video_info": row[0]}
