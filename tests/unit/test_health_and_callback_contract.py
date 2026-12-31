"""Exercise webhook promises across the real task endpoint, SQLite and HTTP."""

import asyncio
import json

import aiosqlite
import httpx
import pytest

from src.api import routes
from src.config import Settings, get_settings
from src.db.database import Database
from src.db.models import CallbackStatus, ErrorCode, FileType, Task, TaskStatus
from src.main import app
from src.services.callback_service import CallbackService, verify_callback_signature
from src.services.file_service import FileService
from src.services.subtitle_policy import SubtitleProvenance
from src.services.task_service import TaskService, build_task_result

VIDEO_ID = "video000123"
VIDEO_URL = f"https://www.youtube.com/watch?v={VIDEO_ID}"
CALLBACK_URL = "https://receiver.example/webhook"
CALLBACK_SECRET = "test-webhook-secret"


@pytest.fixture
async def webhook_app(monkeypatch, tmp_path):
    settings = Settings(api_key="test", data_dir=tmp_path)
    db = Database(settings.db_path)
    await db.connect()
    try:
        files = FileService(db, settings)
        tasks = TaskService(db, settings, files)
        callbacks = CallbackService(db, files)
        monkeypatch.setattr(routes, "_task_service", tasks)
        monkeypatch.setattr(routes, "_callback_service", callbacks, raising=False)
        monkeypatch.setitem(app.dependency_overrides, get_settings, lambda: settings)
        outbound = []

        def receive(request):
            outbound.append(request)
            return httpx.Response(204)

        async_client = httpx.AsyncClient
        monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: async_client(transport=httpx.MockTransport(receive), **kw))
        async with async_client(
            transport=httpx.ASGITransport(app=app), base_url="http://test",
            headers={"X-API-Key": settings.api_key},
        ) as client:
            yield client, db, files, tasks, callbacks, outbound
    finally:
        await db.disconnect()


async def test_two_argument_set_services_clears_callback_service(webhook_app, monkeypatch, tmp_path):
    client, db, files, tasks, callbacks, outbound = webhook_app
    monkeypatch.setattr(routes, "_file_service", None)
    assert routes._callback_service is callbacks
    routes.set_services(tasks, files)
    assert routes._callback_service is None

    await db.get_or_create_video_resource(VIDEO_ID)
    transcript = tmp_path / "captions.json"
    transcript.write_bytes(b"[]")
    await files.create_file_record(VIDEO_ID, FileType.TRANSCRIPT, transcript, language="en", upload_source="manual")
    request = {"video_url": VIDEO_URL, "include_audio": False}
    cached = await client.post("/api/v1/tasks", json=request)
    assert cached.status_code == 200
    assert cached.json()["cache_hit"] is True

    errors = []
    sink_id = routes.logger.add(lambda message: errors.append(message.record["message"]), level="ERROR")
    try:
        response = await client.post("/api/v1/tasks", json={**request, "callback_url": CALLBACK_URL})
    finally:
        routes.logger.remove(sink_id)
    assert response.status_code == 500
    assert response.json() == {"detail": "Internal server error"}
    assert any("Callback service not initialized" in error for error in errors)
    assert not outbound


async def test_cached_request_sends_signed_webhook_without_queueing_download(webhook_app, tmp_path):
    client, db, files, tasks, callbacks, outbound = webhook_app
    await db.get_or_create_video_resource(VIDEO_ID)
    audio = tmp_path / "audio.m4a"
    audio.write_bytes(b"audio")
    await files.create_file_record(VIDEO_ID, FileType.AUDIO, audio, quality="128")
    transcript = tmp_path / "captions.json"
    transcript.write_bytes(b"[]")
    stored = await files.create_file_record(
        VIDEO_ID, FileType.TRANSCRIPT, transcript,
        subtitle_provenance=SubtitleProvenance("en", True, "en-US", "audio_language_match"),
    )

    response = await client.post("/api/v1/tasks", json={
        "video_url": VIDEO_URL, "include_audio": False,
        "callback_url": CALLBACK_URL, "callback_secret": CALLBACK_SECRET,
    })
    assert response.status_code == 201
    body = response.json()
    assert body["cache_hit"] is True
    assert body["status"] == "completed"
    assert body["expires_at"] == stored.expires_at.isoformat().replace("+00:00", "Z")
    task_id = body["task_id"]
    assert task_id
    assert tasks.task_queue.empty()
    task = await db.get_task(task_id)
    assert task is not None and task.completed_at is not None
    assert (task.callback_status, task.callback_attempts) == (CallbackStatus.SUCCESS, 1)
    assert await callbacks.recover_pending_callbacks() == 0

    (delivery,) = outbound
    assert (delivery.method, str(delivery.url)) == ("POST", CALLBACK_URL)
    assert delivery.headers["x-task-id"] == task_id
    assert delivery.headers["content-type"] == "application/json"
    assert verify_callback_signature(delivery.content, delivery.headers["x-signature"], CALLBACK_SECRET)
    assert json.loads(delivery.content) == {
        "task_id": task_id, "status": "completed", "video_id": VIDEO_ID,
        "video_info": None, "error": None,
        "expires_at": stored.expires_at.isoformat().replace("+00:00", "Z"),
        "files": {"audio": None, "transcript": {
            "url": f"/api/v1/files/{stored.id}", "size": 2,
            "format": "json", "bitrate": None, "language": "en", "is_auto": True,
            "audio_language": "en-US", "decision_reason": "audio_language_match",
        }},
    }


@pytest.mark.parametrize("with_transcript", [False, True])
async def test_audio_cache_hit_preserves_caption_availability_without_delivering_it(webhook_app, tmp_path, with_transcript):
    client, db, files, _, callbacks, outbound = webhook_app
    audio = tmp_path / "audio.m4a"
    audio.write_bytes(b"audio")
    await files.create_file_record(VIDEO_ID, FileType.AUDIO, audio, quality="128", upload_source="manual")
    if with_transcript:
        transcript = tmp_path / "captions.json"
        transcript.write_bytes(b"[]")
        await files.create_file_record(VIDEO_ID, FileType.TRANSCRIPT, transcript, language="en", upload_source="manual")

    response = await client.post("/api/v1/tasks", json={
        "video_url": VIDEO_URL, "include_transcript": False, "callback_url": CALLBACK_URL,
    })
    assert response.status_code == 201
    created = response.json()
    assert created["cache_hit"] and created["result"]["has_transcript"] is with_transcript
    saved = await db.get_task(created["task_id"])
    assert saved is not None and saved.transcript_file_id is None
    payload = await callbacks._build_payload(saved)
    polled = await client.get(f"/api/v1/tasks/{saved.id}")
    assert polled.status_code == 200
    assert payload.result.model_dump(mode="json") == polled.json()["result"] == created["result"]
    assert payload.files.transcript is None
    (delivery,) = outbound
    wire = json.loads(delivery.content)
    assert wire["files"]["audio"] is not None and wire["files"]["transcript"] is None
    assert "result" not in wire


async def test_cached_transcript_projection_skips_stale_first_record_without_writes(
    webhook_app, tmp_path, monkeypatch,
):
    _, db, files, _, callbacks, _ = webhook_app
    audio = tmp_path / "audio.m4a"
    audio.write_bytes(b"audio")
    audio_record = await files.create_file_record(VIDEO_ID, FileType.AUDIO, audio, quality="128", upload_source="manual")
    stale_source = tmp_path / "stale.json"
    stale_source.write_bytes(b"[]")
    stale = await files.create_file_record(VIDEO_ID, FileType.TRANSCRIPT, stale_source, language="aa", upload_source="manual")
    valid_source = tmp_path / "valid.json"
    valid_source.write_bytes(b"[]")
    valid = await files.create_file_record(VIDEO_ID, FileType.TRANSCRIPT, valid_source, language="en", upload_source="manual")
    (files.data_dir / stale.filepath).unlink()
    await db.execute("UPDATE files SET created_at = '2020-01-01 00:00:00' WHERE id = ?", (valid.id,))
    records = await db.get_files_by_video(VIDEO_ID)
    transcripts = [record for record in records if record.file_type == FileType.TRANSCRIPT]
    assert transcripts[0].id == stale.id

    task = Task(
        id="cached-stale-first", video_id=VIDEO_ID, video_url=VIDEO_URL,
        status=TaskStatus.COMPLETED, include_audio=True, include_transcript=False,
        audio_file_id=audio_record.id, reused_audio=True,
    )
    before_stale = await db.get_file(stale.id)
    before_valid = await db.get_file(valid.id)
    assert before_stale is not None and before_valid is not None
    writes = []
    execute = db.execute

    async def record_writes(sql, params=()):
        if sql.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE")):
            writes.append(sql)
        return await execute(sql, params)

    monkeypatch.setattr(db, "execute", record_writes)
    projected = await build_task_result(task, files)
    pushed = (await callbacks._build_payload(task)).result
    assert projected is not None and pushed is not None
    assert projected.has_transcript is True and pushed.has_transcript is True
    assert writes == []
    after_stale = await db.get_file(stale.id)
    after_valid = await db.get_file(valid.id)
    assert after_stale is not None and after_valid is not None
    assert after_stale.last_accessed_at == before_stale.last_accessed_at
    assert after_valid.last_accessed_at == before_valid.last_accessed_at


@pytest.mark.parametrize("conflicting_field", ["callback_url", "callback_secret"])
async def test_active_reuse_registers_and_delivers_without_overwriting(webhook_app, conflicting_field):
    client, db, _, tasks, callbacks, outbound = webhook_app
    request = {"video_url": VIDEO_URL}
    original = await client.post("/api/v1/tasks", json=request)
    assert original.status_code == 201
    task_id = original.json()["task_id"]
    request.update(callback_url=CALLBACK_URL, callback_secret=CALLBACK_SECRET)

    for _ in range(2):
        reused = await client.post("/api/v1/tasks", json=request)
        assert reused.status_code == 200
        assert reused.json()["task_id"] == task_id
    conflict = await client.post("/api/v1/tasks", json={**request, conflicting_field: f"{request[conflicting_field]}-other"})
    assert conflict.status_code == 409
    assert tasks.task_queue.qsize() == 1
    assert not outbound

    await db.update_task_status(task_id, TaskStatus.FAILED, ErrorCode.DOWNLOAD_FAILED, "Test failure")
    assert await callbacks.recover_pending_callbacks() == 1
    (delivery,) = outbound
    assert str(delivery.url) == CALLBACK_URL
    assert verify_callback_signature(delivery.content, delivery.headers["x-signature"], CALLBACK_SECRET)
    body = json.loads(delivery.content)
    assert (body["task_id"], body["status"]) == (task_id, "failed")


async def test_active_reuse_rejects_if_task_finishes_before_registration(webhook_app, monkeypatch):
    client, db, _, _, _, outbound = webhook_app
    original = await client.post("/api/v1/tasks", json={"video_url": VIDEO_URL})
    task_id = original.json()["task_id"]
    get_active_tasks = db.get_active_tasks_by_video

    async def get_active_then_finish(video_id):
        active = await get_active_tasks(video_id)
        await db.update_task_status(task_id, TaskStatus.COMPLETED)
        return active

    monkeypatch.setattr(db, "get_active_tasks_by_video", get_active_then_finish)
    response = await client.post("/api/v1/tasks", json={
        "video_url": VIDEO_URL, "callback_url": CALLBACK_URL,
    })
    assert response.status_code == 409
    task = await db.get_task(task_id)
    assert task is not None and task.callback_url is None
    assert not outbound


async def test_active_conflict_does_not_rollback_concurrent_cached_webhook(webhook_app, monkeypatch, tmp_path):
    client, db, files, _, _, outbound = webhook_app
    active_video_id = "video000456"
    active = await client.post("/api/v1/tasks", json={
        "video_url": f"https://www.youtube.com/watch?v={active_video_id}",
        "callback_url": CALLBACK_URL,
    })
    assert active.status_code == 201
    await db.get_or_create_video_resource(VIDEO_ID)
    transcript = tmp_path / "captions.json"
    transcript.write_bytes(b"[]")
    stored = await files.create_file_record(VIDEO_ID, FileType.TRANSCRIPT, transcript, language="en", upload_source="manual")

    cache_inserted = asyncio.Event()
    conflict_waiting_for_lock = asyncio.Event()
    release_cache = asyncio.Event()
    cache_committed = asyncio.Event()
    connection = db._connection
    assert connection is not None
    execute_sql, commit, rollback = connection.execute, connection.commit, connection.rollback
    execute = db.execute
    original_acquire = db._write_lock.acquire
    premature_sql = []
    premature_rollbacks = []

    async def observe_statement(sql, params=()):
        if active_video_id in params and not cache_committed.is_set():
            premature_sql.append(sql)
        return await execute_sql(sql, params)

    async def observe_commit():
        await commit()
        cache_committed.set()

    async def observe_rollback():
        if cache_inserted.is_set() and not cache_committed.is_set():
            premature_rollbacks.append(asyncio.current_task())
        await rollback()

    async def observe_lock_acquire():
        if (cache_inserted.is_set() and not cache_committed.is_set()
                and asyncio.current_task() is not db._transaction_owner):
            conflict_waiting_for_lock.set()
        return await original_acquire()

    async def pause_after_cache_insert(sql, params=()):
        cursor = await execute(sql, params)
        if sql.lstrip().startswith("INSERT INTO tasks"):
            cache_inserted.set()
            await release_cache.wait()
        return cursor

    monkeypatch.setattr(connection, "execute", observe_statement)
    monkeypatch.setattr(connection, "commit", observe_commit)
    monkeypatch.setattr(connection, "rollback", observe_rollback)
    monkeypatch.setattr(db, "execute", pause_after_cache_insert)
    monkeypatch.setattr(db._write_lock, "acquire", observe_lock_acquire)
    async with asyncio.timeout(5), asyncio.TaskGroup() as requests:
        cached_request = requests.create_task(client.post("/api/v1/tasks", json={
            "video_url": VIDEO_URL, "include_audio": False, "callback_url": CALLBACK_URL,
            "callback_secret": CALLBACK_SECRET,
        }))
        await cache_inserted.wait()
        conflict_request = requests.create_task(client.post("/api/v1/tasks", json={
            "video_url": active.json()["video_url"], "callback_url": f"{CALLBACK_URL}-other",
        }))
        await conflict_waiting_for_lock.wait()
        assert db._write_lock.locked()
        assert connection.in_transaction and not cache_committed.is_set()
        assert not conflict_request.done()
        assert not premature_sql and not premature_rollbacks
        release_cache.set()

    assert cache_committed.is_set()
    assert not premature_sql and not premature_rollbacks
    assert conflict_request.result().status_code == 409
    cached = cached_request.result()
    assert cached.status_code == 201
    assert cached.json()["cache_hit"] is True
    task_id = cached.json()["task_id"]
    assert (await client.get(f"/api/v1/tasks/{task_id}")).status_code == 200
    task = await db.get_task(task_id)
    assert task is not None
    assert (task.callback_status, task.callback_attempts) == (CallbackStatus.SUCCESS, 1)
    async with aiosqlite.connect(db.db_path) as observer:
        async with observer.execute(
            """
            SELECT status, transcript_file_id, callback_url, callback_secret,
                   callback_status, callback_attempts
            FROM tasks WHERE id = ?
            """,
            (task_id,),
        ) as cursor:
            assert await cursor.fetchone() == (
                "completed", stored.id, CALLBACK_URL, CALLBACK_SECRET, "success", 1,
            )
    (delivery,) = outbound
    assert (delivery.method, str(delivery.url), delivery.headers["x-task-id"]) == ("POST", CALLBACK_URL, task_id)
    payload = json.loads(delivery.content)
    assert (payload["task_id"], payload["video_id"], payload["status"]) == (task_id, VIDEO_ID, "completed")
