import sqlite3

import pytest

from src.api.schemas import CreateTaskRequest
from src.db.database import Database
from src.db.models import FileType, VideoInfo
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
            INSERT INTO files (id, video_id, file_type, filename, filepath, quality, language)
                VALUES ('old', 'dQw4w9WgXcQ', 'transcript', 'old.srt', 'old.srt', NULL, 'en'),
                       ('marked', 'dQw4w9WgXcQ', 'audio', 'old.m4a', 'old.m4a', 'superseded:marked', NULL),
                       ('active', 'dQw4w9WgXcQ', 'audio', 'new.m4a', 'new.m4a', '128', NULL);
        """)
    for _ in range(2):
        db = Database(path)
        await db.connect()
        try:
            record = await db.get_file("old")
            assert record.language == "en" and record.upload_source == "auto"
            assert record.is_auto is record.audio_language is record.decision_reason is None
            assert record.quality is None and record.is_superseded is False
            schema = await db._fetchone("SELECT sql FROM sqlite_master WHERE type='table' AND name='files'")
            assert schema is not None and "UNIQUE" not in (schema["sql"] or "").upper()
            index_rows = await db._fetchall("PRAGMA index_list(files)")
            assert {row["name"] for row in index_rows if row["partial"] and row["unique"]} == {
                "ux_files_active_audio", "ux_files_active_identity",
            }
            marked = await db.get_file("marked")
            assert (marked.quality, marked.filepath, marked.is_superseded) == ("superseded:marked", "old.m4a", True)
            assert (await db.get_file_by_video("dQw4w9WgXcQ", FileType.AUDIO)).id == "active"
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


@pytest.mark.parametrize(("quality", "old_provenance"), [
    (None, None), ("source", None), (None, SubtitleProvenance("en", True, "en", "audio_language_match")),
])
@pytest.mark.asyncio
async def test_refresh_preserves_historical_content(test_db, file_service, tmp_path, quality, old_provenance):
    video_id = "dQw4w9WgXcQ"
    await test_db.get_or_create_video_resource(video_id)
    old = tmp_path / "old.vtt"
    old.write_bytes(b"old")
    legacy = await file_service.create_file_record(
        video_id, FileType.TRANSCRIPT, old, quality=quality, language="en", subtitle_provenance=old_provenance,
    )
    if old_provenance:
        file_service.settings.subtitle_policy = "manual_only"
    assert (await file_service.get_all_files_for_video(video_id, for_reuse=True))["transcript"] is None
    new = tmp_path / "has-no-language.srt"
    new.write_bytes(b"replacement")
    refreshed = await file_service.create_file_record(
        video_id, FileType.TRANSCRIPT, new, quality=quality,
        subtitle_provenance=SubtitleProvenance("en", False, "en-US", "audio_language_match"),
    )
    assert refreshed.id != legacy.id
    stored, archived = await test_db.get_files_by_video(video_id)
    assert stored.id == refreshed.id and stored.format == "srt"
    assert (stored.language, stored.is_auto, stored.audio_language) == ("en", False, "en-US")
    assert (file_service.data_dir / stored.filepath).read_bytes() == b"replacement"
    assert archived.id == legacy.id and archived.quality == quality and archived.is_superseded
    assert archived.filepath == legacy.filepath
    old_record, old_file = await file_service.get_file(legacy.id)
    assert old_record.filepath == legacy.filepath and old_record.format == "vtt"
    if old_provenance:
        assert old_record.is_auto is True and old_record.decision_reason == old_provenance.decision_reason
    else:
        assert old_record.is_auto is old_record.audio_language is old_record.decision_reason is None
    assert old_file.read_bytes() == b"old"
    assert (await file_service.get_all_files_for_video(video_id, for_reuse=True))["transcript"].id == refreshed.id


@pytest.mark.asyncio
@pytest.mark.parametrize("reason, reusable", [
    (None, False), ("unknown", False), ("original_audio_locked", True), ("single_audio_stream", True),
])
async def test_active_automatic_audio_remains_reusable(test_db, test_settings, file_service, tmp_path, reason, reusable):
    video_id = "dQw4w9WgXcQ"
    await test_db.get_or_create_video_resource(video_id)
    path = tmp_path / "old.m4a"
    path.write_bytes(b"audio")
    record = await file_service.create_file_record(
        video_id, FileType.AUDIO, path, quality="128", audio_decision_reason=reason,
    )
    assert record.upload_source == "auto" and record.decision_reason == reason
    assert file_service.is_reusable_file(record) is reusable
    response = await TaskService(test_db, test_settings, file_service).create_task(CreateTaskRequest(
        video_url=f"https://www.youtube.com/watch?v={video_id}", include_transcript=False,
    ))
    assert response.cache_hit is reusable
    if reusable:
        audio = response.model_dump(mode="json")["files"]["audio"]
        assert record.id in audio["url"]
        assert audio["bitrate"] == 128 and audio["decision_reason"] == reason
        assert {"is_auto", "audio_language"}.isdisjoint(audio)
    else:
        assert response.files is None


@pytest.mark.asyncio
async def test_undefined_language_does_not_persist(test_db, file_service, tmp_path):
    video_id = "dQw4w9WgXcQ"
    await test_db.get_or_create_video_resource(video_id)
    await test_db.update_video_resource(video_id, video_info=VideoInfo(audio_language="und"))
    raw = await test_db._fetchone("SELECT video_info FROM video_resources WHERE video_id = ?", (video_id,))
    assert '"audio_language": null' in raw["video_info"]
    path = tmp_path / "caption.srt"
    path.write_bytes(b"manual caption")
    record = await file_service.create_file_record(
        video_id, FileType.TRANSCRIPT, path,
        subtitle_provenance=SubtitleProvenance("en", False, "und", "script_language_match"),
    )
    stored = await test_db.get_file(record.id)
    assert stored.audio_language is None
    assert stored.is_auto is False
