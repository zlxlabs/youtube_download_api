"""SQLite transaction ownership and atomic manual publication regressions."""

import asyncio
import io
import sqlite3
from dataclasses import replace
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import UploadFile

from src.db.models import FileRecord, FileType, VideoInfo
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
