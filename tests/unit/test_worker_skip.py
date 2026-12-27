"""
Tests for Worker IP ban task skip mechanism.

Verifies that the worker correctly skips incompatible tasks during IP ban
and re-queues them instead of blocking.
"""

from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.core.ip_ban_models import ExecutionDecision, IPBanLevel
from src.core.worker import DownloadWorker
from src.db.models import Task, TaskPriority, TaskStatus
from src.services.task_service import TaskService


def _make_task(
    task_id: str = "task-1",
    include_audio: bool = True,
    include_transcript: bool = True,
    priority: TaskPriority = TaskPriority.NORMAL,
) -> Task:
    """Create a test task."""
    return Task(
        id=task_id,
        video_id=f"video-{task_id}",
        video_url=f"https://youtube.com/watch?v=video-{task_id}",
        status=TaskStatus.PENDING,
        include_audio=include_audio,
        include_transcript=include_transcript,
        priority=priority,
        created_at=datetime.now(timezone.utc),
    )


def _make_worker(*tasks: Task) -> DownloadWorker:
    """Exercise the real queue with stubbed task rows and decisions."""
    db = AsyncMock()
    db.get_task.side_effect = {task.id: task for task in tasks}.get
    db.transition_pending_task.return_value = True
    settings = MagicMock(
        task_timeout=300,
        transcript_interval_min=20,
        transcript_interval_max=40,
        audio_interval_min=60,
        audio_interval_max=600,
    )
    file_service = MagicMock()
    task_service = TaskService(db, settings, file_service)
    for sequence, task in enumerate(tasks):
        task_service.task_queue.put_nowait((0, sequence, task.id))

    worker = DownloadWorker(
        db=db,
        settings=settings,
        task_service=task_service,
        file_service=file_service,
        callback_service=MagicMock(),
        notify_service=MagicMock(),
        metrics_collector=None,
    )
    return worker


class TestGetExecutableTask:
    """Tests for _get_executable_task method."""

    @pytest.mark.asyncio
    async def test_normal_state_returns_first_task(self):
        """When IP ban is NORMAL, should return the first task from queue."""
        task = _make_task("audio-1", include_audio=True)
        worker = _make_worker(task)
        worker._check_ip_ban_and_decide = AsyncMock(return_value=None)

        result_task, result_decision = await worker._get_executable_task()

        assert result_task is task
        assert result_decision is None

    @pytest.mark.asyncio
    async def test_audio_banned_skips_audio_task_returns_transcript(self):
        """
        When AUDIO_BANNED, audio tasks should be skipped.
        If a transcript-only task is next, it should be returned.
        """
        audio_task = _make_task("audio-1", include_audio=True, include_transcript=False)
        transcript_task = _make_task("transcript-1", include_audio=False, include_transcript=True)
        worker = _make_worker(audio_task, transcript_task)

        delay_decision = ExecutionDecision(
            action="delay",
            reason="Audio ban active",
            delay_seconds=3600,
        )
        # Audio task -> delay, transcript task -> None (execute)
        worker._check_ip_ban_and_decide = AsyncMock(
            side_effect=[delay_decision, None, None]
        )

        result_task, result_decision = await worker._get_executable_task()

        assert result_task is transcript_task
        assert result_decision is None

        queue = worker.task_service.task_queue
        assert queue.qsize() == 1
        assert queue.get_nowait() == (0, 0, audio_task.id)

    @pytest.mark.asyncio
    async def test_all_tasks_blocked_sleeps_and_returns_none(self):
        """
        When all tasks in queue are blocked by IP ban,
        should sleep and return None. All tasks should be re-queued.
        """
        audio_task1 = _make_task("audio-1", include_audio=True)
        audio_task2 = _make_task("audio-2", include_audio=True)
        worker = _make_worker(audio_task1, audio_task2)

        delay_decision = ExecutionDecision(
            action="delay",
            reason="Audio ban active",
            delay_seconds=3600,
        )
        worker._check_ip_ban_and_decide = AsyncMock(return_value=delay_decision)
        worker.ip_ban_breaker.get_remaining_time = MagicMock(return_value=1800)

        with patch("asyncio.sleep", new_callable=AsyncMock) as mock_sleep:
            result_task, result_decision = await worker._get_executable_task()

        assert result_task is None
        assert result_decision is None
        # Should sleep for min(remaining, 60) = 60
        mock_sleep.assert_called_once_with(60)
        queue = worker.task_service.task_queue
        assert queue.qsize() == 2
        assert [queue.get_nowait()[2] for _ in range(2)] == [audio_task1.id, audio_task2.id]

    @pytest.mark.asyncio
    async def test_empty_queue_returns_none(self):
        """When queue is empty, should return None without sleeping."""
        worker = _make_worker()
        worker.task_service.dequeue_task = AsyncMock(return_value=None)

        result_task, result_decision = await worker._get_executable_task()

        assert result_task is None
        assert result_decision is None

    @pytest.mark.asyncio
    async def test_probe_task_returned(self):
        """When a task is allowed as a recovery probe, should return it."""
        task = _make_task("probe-1", include_audio=True)
        worker = _make_worker(task)

        probe_decision = ExecutionDecision(
            action="execute",
            reason="Recovery probe allowed",
            is_probe=True,
        )
        worker._check_ip_ban_and_decide = AsyncMock(return_value=probe_decision)

        result_task, result_decision = await worker._get_executable_task()

        assert result_task is task
        assert result_decision is probe_decision
        assert result_decision.is_probe is True
