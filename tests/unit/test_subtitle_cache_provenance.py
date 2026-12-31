import sqlite3

import pytest

from src.api.schemas import CreateTaskRequest
from src.db.database import Database
from src.db.models import FileType
from src.services.subtitle_policy import SubtitleProvenance
from src.services.task_service import TaskService


@pytest.mark.asyncio
async def test_legacy_files_migration_is_incremental_and_idempotent(tmp_path):
    path = tmp_path / "legacy.sqlite"
    with sqlite3.connect(path) as connection:
        connection.executescript("""
            CREATE TABLE files (
                id TEXT PRIMARY KEY, video_id TEXT NOT NULL, file_type TEXT NOT NULL,
                filename TEXT NOT NULL, filepath TEXT NOT NULL, size INTEGER,
                format TEXT, quality TEXT, language TEXT, upload_source TEXT DEFAULT 'auto',
                original_format TEXT, created_at TIMESTAMP, last_accessed_at TIMESTAMP,
                expires_at TIMESTAMP, UNIQUE(video_id, file_type, quality, language)
            );
            INSERT INTO files (id, video_id, file_type, filename, filepath, language)
                VALUES ('old', 'dQw4w9WgXcQ', 'transcript', 'old.srt', 'old.srt', 'en');
        """)
    for _ in range(2):
        db = Database(path)
        await db.connect()
        try:
            record = await db.get_file("old")
            assert record.language == "en" and record.upload_source == "auto"
            assert record.is_auto is record.audio_language is record.decision_reason is None
        finally:
            await db.disconnect()


@pytest.mark.asyncio
@pytest.mark.parametrize(("policy", "source", "is_auto", "reason", "reuse"), [
    ("original_only", "auto", None, None, False),
    ("original_only", "auto", True, "audio_language_match", True),
    ("manual_only", "auto", True, "audio_language_match", False),
    ("manual_only", "auto", None, "audio_language_match", False),
    ("manual_only", "auto", False, "audio_language_match", True),
    ("manual_only", "manual", None, None, True),
])
async def test_new_task_cache_admission(test_db, test_settings, file_service, policy, source, is_auto, reason, reuse):
    test_settings.subtitle_policy = policy
    video_id = "dQw4w9WgXcQ"
    await test_db.get_or_create_video_resource(video_id)
    path = test_settings.data_dir / "non-language-filename.srt"
    path.write_bytes(b"captions")
    record = await file_service.create_file_record(video_id, FileType.TRANSCRIPT, path,
                                                   language="en", upload_source=source)
    await test_db.execute("UPDATE files SET is_auto = ?, audio_language = ?, decision_reason = ? WHERE id = ?",
                          (is_auto, "en" if reason else None, reason, record.id))
    tasks = TaskService(test_db, test_settings, file_service)
    request = CreateTaskRequest(video_url=f"https://www.youtube.com/watch?v={video_id}",
                                include_audio=False, include_transcript=True)
    response = (await tasks.create_task(request)).model_dump(mode="json")
    assert (response["status"] == "completed") is reuse
    if reuse:
        assert response["result"]["has_transcript"] is True
        assert response["result"]["reused_transcript"] is True
        transcript = response["files"]["transcript"]
        assert transcript["language"] == "en"
        assert transcript.get("is_auto") is is_auto
        assert transcript.get("audio_language") == ("en" if reason else None)
        assert transcript.get("decision_reason") == reason
    else:
        assert response["files"] is None
    assert (await test_db.get_file(record.id)).id == record.id
    assert (test_settings.data_dir / record.filepath).read_bytes() == b"captions"


@pytest.mark.asyncio
async def test_refresh_with_a_nonnull_unique_key_retains_file_id(test_db, file_service, tmp_path):
    video_id = "dQw4w9WgXcQ"
    await test_db.get_or_create_video_resource(video_id)
    old = tmp_path / "old.vtt"
    old.write_bytes(b"old")
    legacy = await file_service.create_file_record(video_id, FileType.TRANSCRIPT, old, quality="source", language="en")
    new = tmp_path / "has-no-language.srt"
    new.write_bytes(b"replacement")
    refreshed = await file_service.create_file_record(
        video_id, FileType.TRANSCRIPT, new, quality="source",
        subtitle_provenance=SubtitleProvenance("en", False, "en-US", "audio_language_match"),
    )
    assert refreshed.id == legacy.id
    stored, = await test_db.get_files_by_video(video_id)
    assert stored.id == legacy.id and stored.format == "srt"
    assert (stored.language, stored.is_auto, stored.audio_language) == ("en", False, "en-US")
    assert (file_service.data_dir / stored.filepath).read_bytes() == b"replacement"
