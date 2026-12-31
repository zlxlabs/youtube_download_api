"""HTTP queue and dispatch contracts backed by real SQLite."""

import asyncio
import sqlite3
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import aiosqlite
import httpx
import pytest
from fastapi import FastAPI

from src.api import routes
from src.api.schemas import CreateTaskRequest
from src.config import get_settings
from src.core.ip_ban_models import IPBanLevel
from src.core.worker import DownloadWorker
from src.db.models import CallbackStatus, ErrorCode, FileType, RETRY_QUEUE_PRIORITY, Task, TaskStatus
from src.downloaders.exceptions import DownloaderError
from src.services import task_service
from src.services.callback_service import CallbackService
from src.services.task_service import TaskService
from src.utils.logger import logger

pytestmark = pytest.mark.asyncio


@pytest.fixture
async def stack(test_db, test_settings, file_service, monkeypatch):
    tasks = TaskService(test_db, test_settings, file_service)
    callbacks = CallbackService(test_db, file_service)
    receiver = AsyncMock()
    monkeypatch.setattr(callbacks, "_send_request", receiver)
    monkeypatch.setattr(routes, "_callback_service", callbacks)
    worker = DownloadWorker(test_db, test_settings, tasks, file_service, callbacks, AsyncMock(),
                            downloader_manager=Mock())
    app = FastAPI()
    app.include_router(routes.router)
    app.dependency_overrides.update({get_settings: lambda: test_settings, routes.get_task_service: lambda: tasks})
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test",
        headers={"X-API-Key": test_settings.api_key},
    ) as client:
        yield client, tasks, worker, receiver


def request(video_number, **options):
    return {"video_url": f"https://www.youtube.com/watch?v=video{video_number:06d}", **options}


async def test_http_queue_position_matches_priority_and_fifo(stack, monkeypatch):
    client, tasks, worker, _ = stack
    # Reverse lexical IDs so an accidental UUID tie-breaker fails deterministically.
    ids = iter(("z-first", "a-second", "caption", "urgent"))
    monkeypatch.setattr(task_service, "uuid4", lambda: next(ids))
    for body in (request(1), request(2), request(3, include_audio=False), request(4, priority="urgent")):
        assert (await client.post("/api/v1/tasks", json=body)).status_code == 201

    await tasks.db.get_or_create_video_resource("video000005")
    await tasks.db.create_task(Task(id="retry", video_id="video000005", video_url=request(5)["video_url"]))

    async def queue_fields(task_id):
        response = await client.get(f"/api/v1/tasks/{task_id}")
        assert response.status_code == 200
        return response.json()["position"], response.json()["estimated_wait"]

    assert await queue_fields("retry") == (None, None)
    await tasks.requeue_task("retry", priority=RETRY_QUEUE_PRIORITY)
    ordered = ["urgent", "caption", "z-first", "a-second", "retry"]
    for rank, task_id in enumerate(ordered, 1):
        position, wait = await queue_fields(task_id)
        assert position == rank and wait > 0

    breaker = worker.ip_ban_breaker
    for level in (IPBanLevel.AUDIO_BANNED, IPBanLevel.FULLY_BANNED):
        await breaker.restore_state(
            level=level, last_attempt_at=None, failed_attempts=0,
            banned_at=datetime.now() - timedelta(seconds=3 * tasks.settings.ip_ban_min_wait_before_retry),
        )
        assert breaker.should_allow_attempt("audio")[0] is True
        for task_id in ordered:
            assert await queue_fields(task_id) == (None, None)
        assert breaker.last_attempt_at is None
    await breaker.reset_to_normal()
    assert [(await tasks.get_next_task()).id for _ in ordered] == ordered


async def test_http_create_status_reflects_new_persisted_row(stack, tmp_path):
    client, tasks, _, receiver = stack
    body = request(1, include_transcript=False)
    created = await client.post("/api/v1/tasks", json=body)
    reused = await client.post("/api/v1/tasks", json=body)
    assert (created.status_code, reused.status_code) == (201, 200)
    task_id = created.json()["task_id"]
    assert reused.json()["task_id"] == task_id
    assert (await tasks.db.get_task(task_id)).status == TaskStatus.PENDING

    audio = tmp_path / "audio.m4a"
    audio.write_bytes(b"audio fixture")
    await tasks.file_service.create_file_record(
        "video000001", FileType.AUDIO, audio, quality="128", audio_decision_reason="single_audio_stream",
    )
    cached = await client.post("/api/v1/tasks", json=body)
    callback_url = "https://receiver.example/webhook"
    cached_callback = await client.post("/api/v1/tasks", json={**body, "callback_url": callback_url})
    assert (cached.status_code, cached_callback.status_code) == (200, 201)
    assert cached.json()["task_id"] is None
    callback_id = cached_callback.json()["task_id"]
    saved = await tasks.db.get_task(callback_id)
    assert (saved.status, saved.callback_status) == (TaskStatus.COMPLETED, CallbackStatus.SUCCESS)
    assert receiver.await_args.kwargs["task_id"] == callback_id
    assert (await client.get(f"/api/v1/tasks/{callback_id}")).status_code == 200
    assert tasks.task_queue.qsize() == 1
    schema = (await client.get("/openapi.json")).json()["paths"]["/api/v1/tasks"]["post"]["responses"]
    for code in ("200", "201"):
        assert schema[code]["content"]["application/json"]["schema"]["$ref"].endswith("/CreateTaskResponse")


async def test_explicit_priority_requeue_of_cancelled_task_does_not_change_http_rank(stack):
    client, tasks, _, _ = stack
    cancelled, pending = [await tasks.create_task(CreateTaskRequest(**request(i))) for i in (1, 2)]
    assert (await client.delete(f"/api/v1/tasks/{cancelled.task_id}")).json()["status"] == "cancelled"
    before = (await client.get(f"/api/v1/tasks/{pending.task_id}")).json()
    assert before["position"] == 1

    await tasks.requeue_task(cancelled.task_id, priority=0, sequence=-1)

    after = (await client.get(f"/api/v1/tasks/{pending.task_id}")).json()
    assert (after["position"], after["estimated_wait"]) == (1, before["estimated_wait"])
    assert tasks.task_queue.qsize() == 1
    assert tasks.task_queue.get_nowait()[2] == pending.task_id
    assert (await tasks.db.get_task(cancelled.task_id)).status == TaskStatus.CANCELLED


async def test_cancelled_retry_timer_does_not_requeue(stack, monkeypatch):
    client, tasks, worker, _ = stack
    created = await tasks.create_task(CreateTaskRequest(**request(1)))
    claimed, _ = await worker._get_executable_task()
    assert claimed.id == created.task_id
    worker._running = True
    loop = asyncio.get_running_loop()
    with monkeypatch.context() as patch:
        scheduler = Mock()
        patch.setattr(loop, "call_later", scheduler)
        await worker._handle_download_error(claimed, DownloaderError("test", error_code=ErrorCode.DOWNLOAD_FAILED))
        scheduler.assert_called_once()
    _, expire_retry = scheduler.call_args.args
    assert (await tasks.db.get_task(claimed.id)).status == TaskStatus.PENDING
    assert tasks.task_queue.empty()
    assert (await client.delete(f"/api/v1/tasks/{claimed.id}")).status_code == 200
    await expire_retry()
    assert tasks.task_queue.empty()
    assert (await tasks.db.get_task(claimed.id)).status == TaskStatus.CANCELLED


@pytest.mark.parametrize(("cancelled", "delays"), [
    (False, [1]),
    (True, [1]),
    (False, [1, 2, 4, 8, 16, 30, 30]),
])
async def test_retry_timer_recovers_after_sqlite_read_error(stack, monkeypatch, cancelled, delays):
    client, tasks, worker, _ = stack
    created = await tasks.create_task(CreateTaskRequest(**request(1)))
    claimed, _ = await worker._get_executable_task()
    worker._running = True
    get_task = tasks.db.get_task
    errors = iter(delays)

    async def locked_read(task_id):
        assert task_id == created.task_id
        if next(errors, None) is not None:
            raise sqlite3.OperationalError("database is locked")
        return await get_task(task_id)

    scheduler = Mock(side_effect=lambda *args: Mock(spec=asyncio.TimerHandle))
    loop = asyncio.get_running_loop()
    records = []
    sink = logger.add(lambda message: records.append(message.record["extra"]), level="WARNING")
    try:
        with monkeypatch.context() as patch:
            patch.setattr(loop, "call_later", scheduler)
            await worker._handle_download_error(claimed, DownloaderError("test", error_code=ErrorCode.DOWNLOAD_FAILED))
            scheduler.assert_called_once()
            patch.setattr(tasks.db, "get_task", locked_read)
            for attempts, delay in enumerate(delays, 2):
                retry = scheduler.call_args.args[1]()
                assert retry in worker._retry_tasks
                await retry
                assert scheduler.call_count == attempts
                assert scheduler.call_args.args[0] == delay
                assert tasks.task_queue.empty()
                assert len(worker._retry_timers) == 1
            # The saved callback is the one produced by the failing attempt.
            _, expire = scheduler.call_args.args
    finally:
        logger.remove(sink)
    assert [record for record in records if record.get("task_id") == created.task_id] == [
        {"task_id": created.task_id, "error_type": "OperationalError", "delay_seconds": delay}
        for delay in delays
    ]
    assert (await get_task(created.task_id)).status == TaskStatus.PENDING
    if cancelled:
        assert (await client.delete(f"/api/v1/tasks/{created.task_id}")).status_code == 200

    await expire()
    assert scheduler.call_count == 1 + len(delays)
    assert not worker._retry_tasks and not worker._retry_timers
    if cancelled:
        assert tasks.task_queue.empty()
        assert (await get_task(created.task_id)).status == TaskStatus.CANCELLED
    else:
        assert tasks.task_queue.qsize() == 1
        priority, _, task_id = tasks.task_queue.get_nowait()
        assert (priority, task_id) == (RETRY_QUEUE_PRIORITY, created.task_id)
        assert (await get_task(task_id)).status == TaskStatus.PENDING


@pytest.mark.parametrize("in_flight", [False, True])
async def test_stop_cancels_retry_timer_or_active_enqueue(stack, monkeypatch, in_flight):
    _, tasks, worker, _ = stack
    worker._running = True
    started = asyncio.Event()

    async def waiting_read(task_id):
        started.set()
        await asyncio.Future()

    monkeypatch.setattr(tasks.db, "get_task", waiting_read)
    scheduler = Mock(spec=asyncio.AbstractEventLoop.call_later)
    with monkeypatch.context() as patch:
        patch.setattr(asyncio.get_running_loop(), "call_later", scheduler)
        worker._schedule_retry_enqueue("retrying-task", 10)
    _, expire = scheduler.call_args.args
    if in_flight:
        retry = expire()
        async with asyncio.timeout(5):
            await started.wait()
            assert retry in worker._retry_tasks
            await worker.stop()
        assert retry.cancelled()
    else:
        await worker.stop()
        scheduler.return_value.cancel.assert_called_once_with()
        assert expire() is None
        assert not started.is_set()
    assert not worker._retry_tasks and not worker._retry_timers
    assert scheduler.call_count == 1


async def test_non_database_retry_enqueue_error_is_logged_and_not_retried(stack, monkeypatch):
    _, tasks, worker, _ = stack
    worker._running = True
    monkeypatch.setattr(tasks.db, "get_task", AsyncMock(side_effect=RuntimeError("broken read")))
    records = []
    sink = logger.add(lambda message: records.append(message.record), level="ERROR")
    try:
        with monkeypatch.context() as patch:
            scheduler = Mock()
            patch.setattr(asyncio.get_running_loop(), "call_later", scheduler)
            worker._schedule_retry_enqueue("retrying-task", 10)
            with pytest.raises(RuntimeError, match="broken read"):
                await scheduler.call_args.args[1]()
    finally:
        logger.remove(sink)
    assert scheduler.call_count == 1
    assert records[-1]["extra"] == {"task_id": "retrying-task", "error_type": "RuntimeError"}
    assert records[-1]["exception"].type is RuntimeError
    assert not worker._retry_tasks and not worker._retry_timers


@pytest.mark.parametrize("claim_wins", [False, True])
async def test_http_cancel_arbitrates_with_claim_before_probe(stack, monkeypatch, claim_wins):
    client, tasks, worker, _ = stack
    breaker = worker.ip_ban_breaker
    await breaker.restore_state(
        level=IPBanLevel.AUDIO_BANNED, last_attempt_at=None, failed_attempts=0,
        banned_at=datetime.now() - timedelta(seconds=tasks.settings.ip_ban_min_wait_before_retry + 60),
    )
    created = await tasks.create_task(CreateTaskRequest(**request(1)))
    at_claim, release = asyncio.Event(), asyncio.Event()
    transition = tasks.db.transition_pending_task

    async def gated_transition(task_id, status, *, started_at=None):
        if status != TaskStatus.DOWNLOADING:
            return await transition(task_id, status, started_at=started_at)
        if claim_wins:
            claimed = await transition(task_id, status, started_at=started_at)
        at_claim.set()
        await release.wait()
        return claimed if claim_wins else await transition(task_id, status, started_at=started_at)

    monkeypatch.setattr(tasks.db, "transition_pending_task", gated_transition)
    async with asyncio.timeout(5), asyncio.TaskGroup() as group:
        dispatch = group.create_task(worker._get_executable_task())
        await at_claim.wait()
        assert breaker.last_attempt_at is None
        cancelled = await client.delete(f"/api/v1/tasks/{created.task_id}")
        assert cancelled.status_code == (400 if claim_wins else 200)
        release.set()
    task, decision = dispatch.result()
    saved = await tasks.db.get_task(created.task_id)
    ban_state = await tasks.db.load_ip_ban_state()
    if claim_wins:
        assert task.id == saved.id and decision.is_probe
        assert (saved.status, saved.started_at) == (TaskStatus.DOWNLOADING, task.started_at)
        assert ban_state["last_attempt_at"] is not None
    else:
        assert (task, decision) == (None, None)
        assert (saved.status, saved.started_at) == (TaskStatus.CANCELLED, None)
        assert ban_state["last_attempt_at"] is None
        assert breaker.should_allow_attempt("audio")[0] is True
    assert tasks.task_queue.empty()


async def test_ban_scan_reaches_runnable_task_and_restores_fifo(stack):
    _, tasks, worker, _ = stack
    blocked = [await tasks.create_task(CreateTaskRequest(**request(i, priority="urgent"))) for i in range(25)]
    caption = await tasks.create_task(CreateTaskRequest(**request(25, include_audio=False)))
    await worker.ip_ban_breaker.trigger_audio_ban(reason="test")
    async with asyncio.timeout(5):
        picked, decision = await worker._get_executable_task()
    assert picked.id == caption.task_id and decision is None
    assert (await tasks.db.get_task(picked.id)).status == TaskStatus.DOWNLOADING
    assert [(await tasks.get_next_task()).id for _ in blocked] == [task.task_id for task in blocked]


@pytest.mark.parametrize("fault", ["setup-error", "probe-cancelled", "claim-ack-cancelled"])
async def test_dispatch_failure_releases_claim_and_restores_fifo(stack, monkeypatch, fault):
    _, tasks, worker, _ = stack
    await worker.ip_ban_breaker.restore_state(
        level=IPBanLevel.AUDIO_BANNED, last_attempt_at=None, failed_attempts=0,
        banned_at=datetime.now() - timedelta(seconds=tasks.settings.ip_ban_min_wait_before_retry + 60),
    )
    first, second = [await tasks.create_task(CreateTaskRequest(**request(i))) for i in (1, 2)]
    checkpoint = asyncio.Event()
    transition = tasks.db.transition_pending_task

    async def pause(*args, **kwargs):
        checkpoint.set()
        await asyncio.Future()

    async def committed_without_ack(*args, **kwargs):
        assert await transition(*args, **kwargs)
        await pause()

    if fault == "setup-error":
        worker.downloader_manager.reset_cancel_all.side_effect = RuntimeError("dispatch setup failed")
        with pytest.raises(RuntimeError, match="dispatch setup failed"):
            await worker._get_executable_task()
    else:
        if fault == "probe-cancelled":
            monkeypatch.setattr(worker.ip_ban_breaker, "try_acquire_probe", pause)
        else:
            monkeypatch.setattr(tasks.db, "transition_pending_task", committed_without_ack)
        async with asyncio.timeout(5), asyncio.TaskGroup() as group:
            dispatch = group.create_task(worker._get_executable_task())
            await checkpoint.wait()
            assert (await tasks.db.get_task(first.task_id)).status == TaskStatus.DOWNLOADING
            dispatch.cancel()
            with pytest.raises(asyncio.CancelledError):
                await dispatch

    saved = await tasks.db.get_task(first.task_id)
    assert (saved.status, saved.started_at) == (TaskStatus.PENDING, None)
    assert [(await tasks.get_next_task()).id for _ in range(2)] == [first.task_id, second.task_id]


@pytest.mark.parametrize("delete", [False, True])
async def test_popped_task_keeps_rank_but_delete_prevents_restoration(stack, monkeypatch, delete):
    client, tasks, worker, _ = stack
    first, second = [await tasks.create_task(CreateTaskRequest(**request(i))) for i in (1, 2)]
    started = asyncio.Event()
    get_task = tasks.db.get_task

    async def gated_read(task_id):
        if task_id == first.task_id and not started.is_set():
            started.set()
            await asyncio.Future()
        return await get_task(task_id)

    monkeypatch.setattr(tasks.db, "get_task", gated_read)
    async with asyncio.timeout(5), asyncio.TaskGroup() as group:
        dispatch = group.create_task(worker._get_executable_task())
        await started.wait()
        assert (await client.get(f"/api/v1/tasks/{first.task_id}")).json()["position"] == 1
        assert (await client.get(f"/api/v1/tasks/{second.task_id}")).json()["position"] == 2
        if delete:
            assert (await client.delete(f"/api/v1/tasks/{first.task_id}")).status_code == 200
        dispatch.cancel()
        with pytest.raises(asyncio.CancelledError):
            await dispatch
    queue = tasks.task_queue
    assert not queue.in_flight
    expected = [second.task_id] if delete else [first.task_id, second.task_id]
    assert [queue.get_nowait()[2] for _ in range(queue.qsize())] == expected


async def test_delete_while_scan_holds_deferred_entries(stack, monkeypatch):
    client, tasks, worker, _ = stack
    first, second = [await tasks.create_task(CreateTaskRequest(**request(i))) for i in (1, 2)]
    await worker.ip_ban_breaker.trigger_audio_ban(reason="test")
    scanned, release = asyncio.Event(), asyncio.Event()
    decide = worker._check_ip_ban_and_decide

    async def gated_decide(task, **kwargs):
        if task.id == second.task_id:
            scanned.set()
            await release.wait()
        return await decide(task, **kwargs)

    async def observe_backoff(_seconds):
        # Every remaining pending entry is back before sleep can suspend the worker.
        assert tasks.task_queue.qsize() == 1
        assert tasks.task_queue.position(second.task_id) == 1

    monkeypatch.setattr(worker, "_check_ip_ban_and_decide", gated_decide)
    monkeypatch.setattr("src.core.worker.asyncio", SimpleNamespace(sleep=observe_backoff))
    async with asyncio.timeout(5), asyncio.TaskGroup() as group:
        dispatch = group.create_task(worker._get_executable_task())
        await scanned.wait()
        assert (await client.delete(f"/api/v1/tasks/{first.task_id}")).status_code == 200
        release.set()
    assert dispatch.result() == (None, None)
    assert tasks.task_queue.get_nowait()[2] == second.task_id
    assert tasks.task_queue.empty()


@pytest.mark.parametrize("outcome", ["commit", "rollback", "cancelled_ack"])
async def test_scan_restore_waits_for_delete_outcome(stack, monkeypatch, outcome):
    client, tasks, worker, _ = stack
    created = await tasks.create_task(CreateTaskRequest(**request(1)))
    scanning, awaiting_ack, acknowledge = asyncio.Event(), asyncio.Event(), asyncio.Event()
    lookup_started, release_lookup = asyncio.Event(), asyncio.Event()
    committed = outcome != "rollback"
    transition = tasks.db.transition_pending_task
    get_task = tasks.db.get_task

    async def lookup(task_id):
        if awaiting_ack.is_set() and not lookup_started.is_set():
            lookup_started.set()
            await release_lookup.wait()
        return await get_task(task_id)

    async def scan(*args, **kwargs):
        scanning.set()
        await asyncio.Future()

    async def cancel_with_held_ack(task_id, status):
        assert status == TaskStatus.CANCELLED
        if committed:
            assert await transition(task_id, status)
            awaiting_ack.set()
            await acknowledge.wait()
            return True
        async with tasks.db.transaction():
            assert await transition(task_id, status)
            awaiting_ack.set()
            await acknowledge.wait()
            raise aiosqlite.OperationalError("cancel transaction failed")

    monkeypatch.setattr(worker, "_check_ip_ban_and_decide", scan)
    monkeypatch.setattr(tasks.db, "transition_pending_task", cancel_with_held_ack)
    if outcome == "cancelled_ack":
        monkeypatch.setattr(tasks.db, "get_task", lookup)
    async with asyncio.timeout(5), asyncio.TaskGroup() as group:
        dispatch = group.create_task(worker._get_executable_task())
        await scanning.wait()
        deletion = group.create_task(client.delete(f"/api/v1/tasks/{created.task_id}"))
        await awaiting_ack.wait()
        dispatch.cancel()
        with pytest.raises(asyncio.CancelledError):
            await dispatch
        # Even after a SQLite commit but before acknowledgement, the cancelled
        # entry may never reappear. On rollback the same FIFO entry must survive.
        assert tasks.task_queue.empty()
        if outcome == "cancelled_ack":
            deletion.cancel()
            await lookup_started.wait()
            deletion.cancel()
            release_lookup.set()
            with pytest.raises(asyncio.CancelledError):
                await deletion
        else:
            acknowledge.set()
    if outcome != "cancelled_ack":
        assert deletion.result().status_code == (200 if committed else 503)
    saved = await tasks.db.get_task(created.task_id)
    if committed:
        assert saved.status == TaskStatus.CANCELLED and tasks.task_queue.empty()
    else:
        assert saved.status == TaskStatus.PENDING
        assert tasks.task_queue.get_nowait()[2] == created.task_id


async def test_shutdown_does_not_swallow_worker_cancellation(stack, monkeypatch):
    _, tasks, worker, _ = stack
    created = await tasks.create_task(CreateTaskRequest(**request(1)))
    executing = asyncio.Event()

    async def download(_task):
        executing.set()
        await asyncio.Future()

    monkeypatch.setattr(worker, "_execute_task", download)
    worker._running = True
    async with asyncio.timeout(5), asyncio.TaskGroup() as group:
        run = group.create_task(worker._process_next_task())
        await executing.wait()
        assert (await tasks.db.get_task(created.task_id)).status == TaskStatus.DOWNLOADING
        await worker.stop()
        run.cancel()
        with pytest.raises(asyncio.CancelledError):
            await run
    saved = await tasks.db.get_task(created.task_id)
    assert (saved.status, saved.started_at) == (TaskStatus.PENDING, None)
    assert tasks.task_queue.empty()  # Restored by startup, not while shutting down.
