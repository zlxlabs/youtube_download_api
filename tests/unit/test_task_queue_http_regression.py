"""Queue order, claim/cancel arbitration and HTTP create semantics on real SQLite."""

import asyncio
from types import SimpleNamespace
from datetime import datetime, timedelta
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from fastapi import FastAPI

from src.api import routes
from src.api.schemas import CreateTaskRequest
from src.config import get_settings
from src.core.ip_ban_models import IPBanLevel
from src.core.worker import DownloadWorker
from src.db.models import CallbackStatus, FileType, RETRY_QUEUE_PRIORITY, Task, TaskPriority, TaskStatus
from src.services import task_service
from src.services.callback_service import CallbackService
from src.services.task_service import TaskService


@pytest.fixture
async def queue_app(test_db, test_settings, file_service, monkeypatch):
    tasks = TaskService(test_db, test_settings, file_service)
    callbacks = CallbackService(test_db, file_service)
    receiver = AsyncMock()
    monkeypatch.setattr(callbacks, "_send_request", receiver)
    monkeypatch.setattr(routes, "_callback_service", callbacks)
    app = FastAPI()
    app.include_router(routes.router)
    app.dependency_overrides.update({get_settings: lambda: test_settings, routes.get_task_service: lambda: tasks})
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test",
        headers={"X-API-Key": test_settings.api_key},
    ) as client:
        yield client, tasks, callbacks, receiver


def request(video_number, **options):
    return {"video_url": f"https://www.youtube.com/watch?v=video{video_number:06d}", **options}


async def test_http_queue_position_matches_priority_and_fifo(queue_app, monkeypatch):
    client, tasks, callbacks, _ = queue_app
    # Reverse lexical task IDs so UUID tie-breaking deterministically fails.
    ids = iter(("z-first", "a-second", "caption", "urgent", "retry"))
    monkeypatch.setattr(task_service, "uuid4", lambda: next(ids))
    for body in (request(1), request(2), request(3, include_audio=False), request(4, priority="urgent")):
        assert (await client.post("/api/v1/tasks", json=body)).status_code == 201

    await tasks.db.get_or_create_video_resource("video000005")
    await tasks.db.create_task(Task(
        id="retry", video_id="video000005", video_url=request(5)["video_url"], retry_count=1,
    ))
    pending_retry = (await client.get("/api/v1/tasks/retry")).json()
    assert (pending_retry["position"], pending_retry["estimated_wait"]) == (None, None)
    assert await tasks.get_task("missing") is None
    assert (await client.get("/api/v1/tasks/missing")).status_code == 404

    worker = DownloadWorker(tasks.db, tasks.settings, tasks, tasks.file_service, callbacks, Mock(),
                            downloader_manager=Mock())
    await tasks.requeue_task("retry", RETRY_QUEUE_PRIORITY)
    ordered = ["urgent", "caption", "z-first", "a-second", "retry"]
    for rank, task_id in enumerate(ordered, 1):
        body = (await client.get(f"/api/v1/tasks/{task_id}")).json()
        assert body["position"] == rank
        assert body["estimated_wait"] is not None

    async def queue_fields(task_id):
        body = (await client.get(f"/api/v1/tasks/{task_id}")).json()
        return body["position"], body["estimated_wait"]

    breaker = worker.ip_ban_breaker
    base_wait = tasks.settings.ip_ban_min_wait_before_retry
    await breaker.trigger_audio_ban(reason="test")
    await tasks.db.create_task(Task(
        id="caption-2", video_id="video000006", video_url=request(6)["video_url"],
        include_audio=False, include_transcript=True, priority=TaskPriority.URGENT,
    ))
    await tasks.requeue_task("caption-2", 0)
    # While a ban is active no pending task has a reliable rank, even subtitles.
    for task_id in (*ordered, "caption-2"):
        assert await queue_fields(task_id) == (None, None)
    # Even with the probe window open every task still reports no rank.
    await breaker.restore_state(
        level=IPBanLevel.AUDIO_BANNED, last_attempt_at=None, failed_attempts=0,
        banned_at=datetime.now() - timedelta(seconds=base_wait + 60),
    )
    assert breaker.should_allow_attempt("audio")[0] is True
    for task_id in (*ordered, "caption-2"):
        assert await queue_fields(task_id) == (None, None)

    await breaker.trigger_full_ban(reason="test")
    for task_id in (*ordered, "caption-2"):
        assert await queue_fields(task_id) == (None, None)
    # Even once the probe wait has elapsed, a full ban leaves no reliable rank.
    await breaker.restore_state(
        level=IPBanLevel.FULLY_BANNED, last_attempt_at=None, failed_attempts=0,
        banned_at=datetime.now() - timedelta(seconds=1.5 * base_wait),
    )
    assert await queue_fields("caption") == (None, None)
    assert await queue_fields("urgent") == (None, None)
    assert breaker.last_attempt_at is None
    ordered.insert(1, "caption-2")
    await breaker.reset_to_normal()
    assert [(await tasks.get_next_task()).id for _ in ordered] == ordered


async def test_http_create_status_reflects_new_persisted_row(queue_app, tmp_path):
    client, tasks, _, receiver = queue_app
    body = request(1, include_transcript=False)
    created = await client.post("/api/v1/tasks", json=body)
    reused = await client.post("/api/v1/tasks", json=body)
    assert (created.status_code, reused.status_code) == (201, 200)
    task_id = created.json()["task_id"]
    assert reused.json()["task_id"] == task_id
    assert (await tasks.db.get_task(task_id)).status == TaskStatus.PENDING

    audio = tmp_path / "audio.m4a"
    audio.write_bytes(b"audio")
    await tasks.file_service.create_file_record("video000001", FileType.AUDIO, audio, quality="128")
    cached = await client.post("/api/v1/tasks", json=body)
    callback_url = "https://receiver.example/webhook"
    cached_callback = await client.post("/api/v1/tasks", json={**body, "callback_url": callback_url})
    assert (cached.status_code, cached_callback.status_code) == (200, 201)
    assert cached.json()["task_id"] is None
    callback_id = cached_callback.json()["task_id"]
    task = await tasks.db.get_task(callback_id)
    assert task.status == TaskStatus.COMPLETED and task.callback_status == CallbackStatus.SUCCESS
    assert receiver.await_args.kwargs["task_id"] == callback_id
    assert (await client.get(f"/api/v1/tasks/{callback_id}")).status_code == 200
    assert tasks.task_queue.qsize() == 1
    schema = (await client.get("/openapi.json")).json()["paths"]["/api/v1/tasks"]["post"]["responses"]
    for code in ("200", "201"):
        assert schema[code]["content"]["application/json"]["schema"]["$ref"].endswith("/CreateTaskResponse")


@pytest.mark.parametrize("claim_wins", [False, True])
async def test_claim_and_cancel_arbitrate_before_spending_a_probe(queue_app, monkeypatch, claim_wins, tmp_path):
    _, tasks, callbacks, receiver = queue_app
    worker = DownloadWorker(tasks.db, tasks.settings, tasks, tasks.file_service, callbacks, AsyncMock(),
                            downloader_manager=Mock())
    await worker.ip_ban_breaker.restore_state(
        level=IPBanLevel.AUDIO_BANNED, last_attempt_at=None, failed_attempts=0,
        banned_at=datetime.now() - timedelta(seconds=tasks.settings.ip_ban_min_wait_before_retry + 60),
    )
    task = await tasks.create_task(CreateTaskRequest(**request(
        1, include_transcript=False, callback_url="https://receiver.example/webhook",
    )))
    at_claim, release_claim = asyncio.Event(), asyncio.Event()
    transition = tasks.db.transition_pending_task

    async def gated_transition(task_id, status, *, started_at=None):
        if status != TaskStatus.DOWNLOADING:
            return await transition(task_id, status, started_at=started_at)
        if claim_wins:
            claimed = await transition(task_id, status, started_at=started_at)
        at_claim.set()
        await release_claim.wait()
        return claimed if claim_wins else await transition(task_id, status, started_at=started_at)

    async def download(claimed_task):
        audio = tmp_path / "downloaded.m4a"
        audio.write_bytes(b"audio")
        record = await tasks.file_service.create_file_record(claimed_task.video_id, FileType.AUDIO, audio)
        return {"audio_file_id": record.id, "transcript_file_id": None,
                "reused_audio": False, "reused_transcript": False}

    monkeypatch.setattr(tasks.db, "transition_pending_task", gated_transition)
    execute = AsyncMock(side_effect=download)
    monkeypatch.setattr(worker, "_execute_task", execute)
    monkeypatch.setattr(worker, "_get_adaptive_wait_time", lambda task: 0)
    worker._running = True
    async with asyncio.timeout(8), asyncio.TaskGroup() as group:
        group.create_task(worker._process_next_task())
        await at_claim.wait()
        assert worker.ip_ban_breaker.last_attempt_at is None
        if claim_wins:
            with pytest.raises(ValueError, match="downloading"):
                await tasks.cancel_task(task.task_id)
        else:
            assert (await tasks.cancel_task(task.task_id)).status == TaskStatus.CANCELLED
        release_claim.set()
    await worker.stop()

    stored = await tasks.db.get_task(task.task_id)
    ban_state = await tasks.db.load_ip_ban_state()
    if claim_wins:
        assert stored.status == TaskStatus.COMPLETED
        assert stored.started_at is not None
        assert ban_state["last_attempt_at"] is not None
        execute.assert_awaited_once()
        receiver.assert_awaited_once()
    else:
        assert stored.status == TaskStatus.CANCELLED
        assert ban_state["last_attempt_at"] is None
        assert worker.ip_ban_breaker.should_allow_attempt("audio")[0] is True
        execute.assert_not_awaited()
        assert await callbacks.recover_pending_callbacks() == 0
        receiver.assert_not_awaited()


async def test_ban_scan_reaches_compatible_task_behind_blocked_fifo_batch(queue_app):
    _, tasks, callbacks, _ = queue_app
    worker = DownloadWorker(tasks.db, tasks.settings, tasks, tasks.file_service, callbacks, Mock(),
                            downloader_manager=Mock())
    # Higher priority than the runnable subtitle task and beyond the old 20-entry limit.
    blocked = [await tasks.create_task(CreateTaskRequest(**request(i, priority="urgent")))
               for i in range(1, 26)]
    caption = await tasks.create_task(CreateTaskRequest(**request(26, include_audio=False)))
    await worker.ip_ban_breaker.trigger_audio_ban(reason="test")

    async with asyncio.timeout(5):
        picked, decision = await worker._get_executable_task()

    assert picked.id == caption.task_id and decision is None
    assert (await tasks.db.get_task(picked.id)).status == TaskStatus.DOWNLOADING
    assert [(await tasks.get_next_task()).id for _ in blocked] == [task.task_id for task in blocked]


@pytest.mark.parametrize("fault", ["probe-error", "probe-cancelled", "claim-ack-cancelled", "setup-error"])
async def test_dispatch_failure_releases_claim_and_restores_fifo(queue_app, monkeypatch, fault):
    _, tasks, callbacks, receiver = queue_app
    worker = DownloadWorker(tasks.db, tasks.settings, tasks, tasks.file_service, callbacks, Mock(),
                            downloader_manager=Mock())
    await worker.ip_ban_breaker.restore_state(
        level=IPBanLevel.AUDIO_BANNED, last_attempt_at=None, failed_attempts=0,
        banned_at=datetime.now() - timedelta(seconds=tasks.settings.ip_ban_min_wait_before_retry + 60),
    )
    first, second = [await tasks.create_task(CreateTaskRequest(**request(i))) for i in (1, 2)]
    at_failure, blocked = asyncio.Event(), asyncio.Event()
    attempt = worker.ip_ban_breaker.try_acquire_probe
    transition = tasks.db.transition_pending_task

    async def interrupted_probe(*args, **kwargs):
        at_failure.set()
        if fault == "probe-error":
            raise RuntimeError("dispatch fault")
        await blocked.wait()
        return await attempt(*args, **kwargs)

    async def interrupted_ack(*args, **kwargs):
        result = await transition(*args, **kwargs)
        at_failure.set()
        await blocked.wait()
        return result

    def broken_setup():
        raise RuntimeError("dispatch fault")

    if fault.startswith("probe-"):
        monkeypatch.setattr(worker.ip_ban_breaker, "try_acquire_probe", interrupted_probe)
    elif fault == "claim-ack-cancelled":
        monkeypatch.setattr(tasks.db, "transition_pending_task", interrupted_ack)
    else:
        monkeypatch.setattr(worker.downloader_manager, "reset_cancel_all", broken_setup)

    if fault.endswith("cancelled"):
        async with asyncio.timeout(5), asyncio.TaskGroup() as group:
            dispatch = group.create_task(worker._get_executable_task())
            await at_failure.wait()
            assert (await tasks.db.get_task(first.task_id)).status == TaskStatus.DOWNLOADING
            dispatch.cancel()
            with pytest.raises(asyncio.CancelledError):
                await dispatch
    else:
        with pytest.raises(RuntimeError, match="dispatch fault"):
            await worker._get_executable_task()

    restored = await tasks.db.get_task(first.task_id)
    assert restored.status == TaskStatus.PENDING and restored.started_at is None
    receiver.assert_not_awaited()
    assert (await tasks.get_next_task()).id == first.task_id
    assert (await tasks.get_next_task()).id == second.task_id


def scan_worker(queue_app):
    _, tasks, callbacks, _ = queue_app
    return DownloadWorker(tasks.db, tasks.settings, tasks, tasks.file_service, callbacks, Mock(),
                          downloader_manager=Mock()), tasks


@pytest.mark.parametrize("count", [1, 30])
async def test_cancel_during_scan_keeps_every_popped_task(queue_app, monkeypatch, count):
    worker, tasks = scan_worker(queue_app)
    blocked = [await tasks.create_task(CreateTaskRequest(**request(i))) for i in range(1, count + 1)]
    await worker.ip_ban_breaker.trigger_audio_ban(reason="test")
    scan_done, restoring = asyncio.Event(), asyncio.Event()
    decide, execute = worker._check_ip_ban_and_decide, tasks.db.execute
    checked = 0

    async def last_checked(*args, **kwargs):
        nonlocal checked
        result = await decide(*args, **kwargs)
        checked += 1
        if checked == count:
            scan_done.set()
        return result

    async def gate_restore(sql, params=()):
        if scan_done.is_set():
            # Reached only if restoring the batch suspends on the database.
            restoring.set()
            await asyncio.Event().wait()
        return await execute(sql, params)

    async def no_sleep(_seconds):
        return None

    monkeypatch.setattr(worker, "_check_ip_ban_and_decide", last_checked)
    monkeypatch.setattr(tasks.db, "execute", gate_restore)
    # Swap only the worker module's handle so the test loop keeps the real sleep.
    proxy = SimpleNamespace(**{name: getattr(asyncio, name) for name in dir(asyncio) if not name.startswith("_")})
    proxy.sleep = no_sleep
    monkeypatch.setattr("src.core.worker.asyncio", proxy)
    async with asyncio.timeout(5):
        dispatch = asyncio.create_task(worker._get_executable_task())
        await asyncio.wait([dispatch], timeout=0.5)
        if not dispatch.done():
            # Only a batch restore that suspends on the database can still be running.
            restoring.set()
            dispatch.cancel()
            with pytest.raises(asyncio.CancelledError):
                await dispatch
        assert await dispatch == (None, None)
    assert not restoring.is_set()
    monkeypatch.setattr(tasks.db, "execute", execute)

    assert [(await tasks.get_next_task()).id for _ in blocked] == [task.task_id for task in blocked]
    assert await tasks.get_next_task() is None


async def test_cancel_while_reading_popped_task_does_not_lose_it(queue_app, monkeypatch):
    _, tasks, callbacks, _ = queue_app
    created = [await tasks.create_task(CreateTaskRequest(**request(i))) for i in range(3)]
    reading = asyncio.Event()
    get_task, first = tasks.db.get_task, created[0].task_id

    async def slow_read(task_id):
        if task_id == first:
            reading.set()
            await asyncio.Event().wait()
        return await get_task(task_id)

    monkeypatch.setattr(tasks.db, "get_task", slow_read)
    async with asyncio.timeout(5), asyncio.TaskGroup() as group:
        popper = group.create_task(tasks.get_next_task())
        await reading.wait()
        popper.cancel()
        with pytest.raises(asyncio.CancelledError):
            await popper
    monkeypatch.setattr(tasks.db, "get_task", get_task)

    # The popped entry went back before the cancellation propagated.
    async with asyncio.timeout(5):
        assert [(await tasks.get_next_task()).id for _ in created] == [task.task_id for task in created]


async def test_cancel_during_dequeue_read_is_not_requeued(queue_app, monkeypatch):
    _, tasks, _, _ = queue_app
    first = await tasks.create_task(CreateTaskRequest(**request(1)))
    second = await tasks.create_task(CreateTaskRequest(**request(2)))
    reading = asyncio.Event()
    get_task = tasks.db.get_task
    calls = 0

    async def gated_read(task_id):
        nonlocal calls
        if task_id == first.task_id and calls == 0:
            calls += 1
            reading.set()
            await asyncio.Event().wait()
        return await get_task(task_id)

    monkeypatch.setattr(tasks.db, "get_task", gated_read)
    async with asyncio.timeout(5), asyncio.TaskGroup() as group:
        consumer = group.create_task(tasks.get_next_task())
        await reading.wait()
        assert (await tasks.cancel_task(first.task_id)).status == TaskStatus.CANCELLED
        consumer.cancel()
        with pytest.raises(asyncio.CancelledError):
            await consumer
    monkeypatch.setattr(tasks.db, "get_task", get_task)

    # The cancelled entry was popped from the heap and must not be put back.
    assert [entry[2] for entry in tasks._task_queue._queue] == [second.task_id]


async def test_cancel_during_worker_deferred_scan_is_not_requeued(queue_app, monkeypatch):
    _, tasks, callbacks, _ = queue_app
    worker = DownloadWorker(tasks.db, tasks.settings, tasks, tasks.file_service, callbacks, Mock(),
                            downloader_manager=Mock())
    first = await tasks.create_task(CreateTaskRequest(**request(1)))
    second = await tasks.create_task(CreateTaskRequest(**request(2)))
    await worker.ip_ban_breaker.trigger_audio_ban(reason="test")
    scanned, release = asyncio.Event(), asyncio.Event()
    decide = worker._check_ip_ban_and_decide
    checked = 0

    async def gated_decide(task, acquire_probe=True):
        nonlocal checked
        result = await decide(task, acquire_probe=acquire_probe)
        checked += 1
        if checked == 1:
            scanned.set()
            await release.wait()
        return result

    async def no_sleep(_seconds):
        return None

    monkeypatch.setattr(worker, "_check_ip_ban_and_decide", gated_decide)
    proxy = SimpleNamespace(**{name: getattr(asyncio, name) for name in dir(asyncio) if not name.startswith("_")})
    proxy.sleep = no_sleep
    monkeypatch.setattr("src.core.worker.asyncio", proxy)
    async with asyncio.timeout(5):
        dispatch = asyncio.create_task(worker._get_executable_task())
        await scanned.wait()
        assert (await tasks.cancel_task(first.task_id)).status == TaskStatus.CANCELLED
        release.set()
        assert await dispatch == (None, None)

    # The deferred cancelled entry was watched and is skipped when the batch returns.
    assert [entry[2] for entry in tasks._task_queue._queue] == [second.task_id]


async def test_queue_position_counts_in_flight_during_dispatch(queue_app, monkeypatch):
    client, tasks, callbacks, _ = queue_app
    worker = DownloadWorker(tasks.db, tasks.settings, tasks, tasks.file_service, callbacks, Mock(),
                            downloader_manager=Mock())
    first = await tasks.create_task(CreateTaskRequest(**request(1)))
    second = await tasks.create_task(CreateTaskRequest(**request(2)))
    reading, allow_read = asyncio.Event(), asyncio.Event()
    get_task = tasks.db.get_task
    first_reads = 0

    async def gated_read(task_id):
        nonlocal first_reads
        if task_id == first.task_id and first_reads == 0:
            first_reads += 1
            reading.set()
            await allow_read.wait()
        return await get_task(task_id)

    async def position(task_id):
        response = await client.get(f"/api/v1/tasks/{task_id}")
        assert response.status_code == 200
        return response.json()["position"]

    monkeypatch.setattr(tasks.db, "get_task", gated_read)
    async with asyncio.timeout(5):
        dispatch = asyncio.create_task(worker._get_executable_task())
        await reading.wait()
        assert await position(first.task_id) == 1
        assert await position(second.task_id) == 2
        allow_read.set()
        picked, decision = await dispatch

    assert picked.id == first.task_id and decision is None
    assert (await tasks.db.get_task(first.task_id)).status == TaskStatus.DOWNLOADING
    assert await position(second.task_id) == 1
    assert tasks._task_queue._in_flight_entries == []


async def test_retry_requeue_with_priority_does_not_read_task(queue_app, monkeypatch):
    _, tasks, _, _ = queue_app
    task = await tasks.create_task(CreateTaskRequest(**request(1)))
    dequeued = await tasks.dequeue_task(wait=False)
    assert dequeued is not None and dequeued[0].id == task.task_id

    get_task = tasks.db.get_task

    async def failing_read(task_id):
        raise RuntimeError("transient read failure")

    monkeypatch.setattr(tasks.db, "get_task", failing_read)
    await tasks.requeue_task(task.task_id, RETRY_QUEUE_PRIORITY)
    monkeypatch.setattr(tasks.db, "get_task", get_task)

    requeued = await tasks.dequeue_task(wait=False)
    assert requeued is not None
    assert (requeued[0].id, requeued[1][0]) == (task.task_id, RETRY_QUEUE_PRIORITY)


async def test_requeue_without_priority_reads_and_computes_queue_priority(queue_app):
    _, tasks, _, _ = queue_app
    task = await tasks.create_task(CreateTaskRequest(**request(1)))
    assert await tasks.dequeue_task(wait=False) is not None

    await tasks.requeue_task(task.task_id)
    requeued = await tasks.dequeue_task(wait=False)
    assert requeued is not None and requeued[0].id == task.task_id
    assert requeued[1][0] == 2
