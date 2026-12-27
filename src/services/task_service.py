"""
Task service module.

Handles task creation, querying, and resource-based deduplication.
Implements file-level caching: if requested resources already exist,
returns them without creating a new download task.
"""

import asyncio
from contextlib import AbstractContextManager, contextmanager
from datetime import datetime, timezone
from heapq import heapify
from itertools import count
from pathlib import Path
from collections.abc import Iterable, Iterator
from typing import Optional
from uuid import uuid4

from src.api.schemas import (
    CreateTaskRequest,
    ErrorInfoResponse,
    FileInfoResponse,
    FilesResponse,
    RequestModeResponse,
    ResultInfoResponse,
    TaskListResponse,
    TaskResponse,
    VideoInfoResponse,
)
from src.config import Settings
from src.core.ip_ban_breaker import IPBanCircuitBreaker
from src.core.ip_ban_models import IPBanLevel
from src.db.database import Database
from src.db.models import (
    CallbackStatus,
    ErrorCode,
    FileType,
    Task,
    TaskStatus,
    TaskPriority,
    calculate_queue_priority,
)
from src.downloaders.exceptions import DownloaderError
from src.downloaders.manager import DownloaderManager
from src.services.file_service import FileService
from src.services.files_view import build_files_response
from src.utils.helpers import extract_video_id
from src.utils.keyed_lock import KeyedLockManager
from src.utils.logger import logger


# 前置检查中，元数据获取抛出 DownloaderError 时，哪些错误码代表视频已明确不可下载，
# 应该拒绝创建任务。不在此集合内的错误码（如网络错误、限流等）一律 fail-open。
#
# VIDEO_REGION_BLOCKED 不在此列：地区限制是下载器/出口位置相关的错误（本地部署
# 探测到的地区限制不代表其他下载器/远端服务也下载不了），不是视频的客观终态，
# 详见 src.downloaders.models.CONTENT_LEVEL_ERROR_CODES 的注释。与该集合保持
# 语义一致，避免同一个错误码在两处出现不同判定。
_PRECHECK_REJECT_ERROR_CODES = frozenset(
    {
        ErrorCode.VIDEO_UNAVAILABLE,
        ErrorCode.VIDEO_PRIVATE,
        ErrorCode.VIDEO_LIVE_STREAM,
    }
)


class VideoNotDownloadableError(Exception):
    """
    视频不可下载错误。

    在 create_task 的前置检查阶段，一旦通过元数据探测明确判定视频不可下载
    （直播中/预约首播/已被删除/私享等，见 _PRECHECK_REJECT_ERROR_CODES）时抛出。
    地区限制（VIDEO_REGION_BLOCKED）不在此列——它是下载器/出口位置相关的错误，
    不是视频客观状态，不会触发本异常，详见 _PRECHECK_REJECT_ERROR_CODES 的注释。
    API 层捕获后返回 HTTP 422，避免下游客户端异步等待到下载阶段才收到失败反馈。
    """

    def __init__(self, video_id: str, error_code: ErrorCode, message: str):
        self.video_id = video_id
        self.error_code = error_code
        self.message = message
        super().__init__(message)


class CallbackConflictError(Exception):
    """The covering active task cannot accept the requested webhook."""


QueueEntry = tuple[int, int, str]


class TaskQueue(asyncio.PriorityQueue[QueueEntry]):
    _queue: list[QueueEntry]  # Heap initialized by asyncio.PriorityQueue.

    def __init__(self) -> None:
        super().__init__()
        self._discard_watchers: list[set[str]] = []
        self._in_flight_entries: list[QueueEntry] = []

    def position(self, task_id: str) -> int | None:
        """1-based rank computed from the heap and popped-but-unclaimed entries."""
        snapshot = [*self._queue, *self._in_flight_entries]
        entry = next((item for item in snapshot if item[2] == task_id), None)
        if entry is None:
            return None
        return 1 + sum(1 for item in snapshot if item < entry)

    def add_in_flight(self, entry: QueueEntry) -> None:
        self._in_flight_entries.append(entry)

    def remove_in_flight(self, task_id: str) -> None:
        self._in_flight_entries = [
            entry for entry in self._in_flight_entries if entry[2] != task_id
        ]

    @contextmanager
    def track_discards(self) -> Iterator[set[str]]:
        watcher: set[str] = set()
        self._discard_watchers.append(watcher)
        try:
            yield watcher
        finally:
            for index, active in enumerate(self._discard_watchers):
                if active is watcher:
                    del self._discard_watchers[index]
                    break
            if not self._discard_watchers:
                self._in_flight_entries.clear()

    def discard(self, task_id: str) -> None:
        for watcher in self._discard_watchers:
            watcher.add(task_id)
        self.remove_in_flight(task_id)
        remaining = [entry for entry in self._queue if entry[2] != task_id]
        removed = len(self._queue) - len(remaining)
        if removed:
            self._queue[:] = remaining
            heapify(self._queue)
            for _ in range(removed):
                self.task_done()

    def requeue_many_nowait(self, entries: Iterable[QueueEntry]) -> None:
        """Put a whole batch back without suspending, skipping tasks cancelled meanwhile."""
        for entry in entries:
            self.remove_in_flight(entry[2])
            if not any(entry[2] in watcher for watcher in self._discard_watchers):
                self.put_nowait(entry)


class TaskService:
    """
    Service for managing download tasks.

    Implements resource-based caching: checks if requested files already exist
    before creating download tasks. Files are shared across tasks for the same video.
    """

    def __init__(
        self,
        db: Database,
        settings: Settings,
        file_service: FileService,
        downloader_manager: Optional[DownloaderManager] = None,
    ):
        """
        Initialize task service.

        Args:
            db: Database instance.
            settings: Application settings.
            file_service: File service for resource management.
            downloader_manager: Optional downloader manager, used for the
                pre-creation availability check (precheck). When None (default)
                or when ``settings.precheck_enabled`` is False, precheck is
                fully skipped so existing callers/tests are unaffected.
        """
        self.db = db
        self.settings = settings
        self.file_service = file_service
        self.downloader_manager = downloader_manager
        # The sequence is the FIFO tie-breaker, independent of the task UUID.
        self._task_queue = TaskQueue()
        self._queue_sequence = count()
        self._queue_updates = asyncio.Lock()
        self.ip_ban_breaker: IPBanCircuitBreaker | None = None

        # 按 video_id 的进程内互斥锁：串行化 create_task 里"文件缓存检查 ->
        # 活跃任务检查 -> precheck -> 建任务"整段临界区，防止同一视频并发 POST 时
        # 两个请求都通过活跃任务检查、各自 await precheck（最长 precheck_timeout）
        # 后重复插入任务。
        #
        # 使用引用计数的 KeyedLockManager（而非"超过阈值按 locked() 判断清理"），
        # 原因见 Codex 第10轮问题2：asyncio.Lock 在"持有者 release() 之后、排队
        # waiter 尚未被事件循环恢复"的窗口里 locked() 返回 False，按阈值清理会把
        # 仍有 waiter 排队的条目误删，导致后来者创建一把全新的锁绕开排队并发穿过
        # 临界区，锁失去互斥意义。引用计数从根本上避免了这个问题，字典大小天然
        # 有界于"当前正在使用中的 video_id 数量"，不再需要显式上限/清理逻辑。
        #
        # 注：DownloaderManager._metadata_locks（见 downloaders/manager.py）目前
        # 仍是同款按阈值 + locked() 清理的旧策略，本轮未同步修复——它的竞态后果
        # 只是重复拉一次元数据（幂等、无害），不影响正确性，留待后续按需处理。
        self._video_locks = KeyedLockManager()

    @property
    def task_queue(self) -> asyncio.PriorityQueue[QueueEntry]:
        """Get the task queue."""
        return self._task_queue

    async def create_task(self, request: CreateTaskRequest) -> TaskResponse:
        response, _ = await self.create_task_with_outcome(request)
        return response

    async def create_task_with_outcome(self, request: CreateTaskRequest) -> tuple[TaskResponse, bool]:
        """
        Create a new download task or return cached resources.

        Resource-based caching logic:
        1. Check if requested files already exist for this video
        2. If all needed files exist -> return immediately with cached resources
        3. If some files missing -> create task to download missing files
        4. If active task exists for same video -> return existing task

        并发安全：整个方法体（文件缓存检查/活跃任务检查/precheck/建任务）都在
        video 级锁内执行（见 self._video_locks，KeyedLockManager），串行化同一
        视频的并发请求，避免 TOCTOU 窗口内重复建任务。不同视频使用不同的锁实例，
        互不阻塞。

        Args:
            request: Task creation request.

        Returns:
            (response, created): whether this call persisted a new task row.
        """
        video_id = extract_video_id(request.video_url)
        if not video_id:
            raise ValueError("Invalid YouTube URL")

        async with self._video_locks.acquire(video_id):
            return await self._create_task_locked(video_id, request)

    async def _create_task_locked(
        self, video_id: str, request: CreateTaskRequest
    ) -> tuple[TaskResponse, bool]:
        """Create or reuse a task while holding the video lock."""
        # Check existing resources for this video
        existing_files = await self.file_service.get_all_files_for_video(video_id)
        existing_audio = existing_files.get("audio")
        existing_transcript = existing_files.get("transcript")

        # Determine what we need
        need_audio = request.include_audio and existing_audio is None
        need_transcript = request.include_transcript and existing_transcript is None

        # If all requested resources exist, return immediately (cache hit)
        if not need_audio and not need_transcript:
            logger.info(f"Cache hit for video {video_id}: all requested resources exist")
            response = await self._build_cached_response(
                video_id=video_id,
                video_url=request.video_url,
                request=request,
                audio_file=existing_audio,
                transcript_file=existing_transcript,
            )
            if request.callback_url:
                # Commit a terminal outbox row before returning; no download is queued.
                task_id = str(uuid4())
                async with self.db.transaction():
                    await self.db.execute(
                        """
                        INSERT INTO tasks (
                            id, video_id, video_url, status, priority,
                            include_audio, include_transcript, audio_file_id,
                            transcript_file_id, reused_audio, reused_transcript,
                            callback_url, callback_secret, callback_status, created_at, completed_at
                        ) VALUES (?, ?, ?, 'completed', ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?)
                        """,
                        (
                            task_id, video_id, request.video_url, request.priority.value,
                            request.include_audio, request.include_transcript,
                            existing_audio.id if request.include_audio and existing_audio else None,
                            existing_transcript.id if request.include_transcript and existing_transcript else None,
                            request.include_audio, request.include_transcript,
                            str(request.callback_url), request.callback_secret,
                            response.created_at, response.completed_at,
                        ),
                    )
                response.task_id = task_id
                response.priority = request.priority
            return response, response.task_id is not None

        # Check for active (pending/downloading) tasks for same video.
        # 同一视频允许同时存在多条活跃任务（如旧的 audio-only 任务仍在跑，又来了
        # 一个 transcript-only 请求）。取全部活跃任务而非只取最新一条，避免只看
        # 最新一条时漏掉更早的、恰好覆盖本次请求的任务，造成重复创建。
        active_tasks = await self.db.get_active_tasks_by_video(video_id)
        if active_tasks:
            # 需求覆盖校验：任意一条活跃任务只要涵盖本次请求"剩余需要"的资源即可复用。
            # 注意这里对照的是 need_audio/need_transcript（剩余需求），而不是
            # request.include_audio/include_transcript（原始请求）——文件级缓存
            # 已命中的部分不需要任何任务提供，不应计入覆盖判断。
            # 例：音频已缓存（need_audio=False）+ 字幕未缓存（need_transcript=True），
            # 一条只请求了字幕的活跃任务已经能覆盖剩余需求，即使它 include_audio=False，
            # 也应当被复用，而不是因为"没请求音频"被误判为不覆盖。
            # 全部活跃任务都覆盖不足时才创建新任务（文件级缓存会让重复部分开销很小）。
            for active_task in active_tasks:
                covers_audio = (not need_audio) or active_task.include_audio
                covers_transcript = (not need_transcript) or active_task.include_transcript
                if covers_audio and covers_transcript:
                    if request.callback_url:
                        url, secret = str(request.callback_url), request.callback_secret
                        # The worker may finish between the active-task read and registration.
                        # Never overwrite a different callback or attach to a terminal row.
                        async with self.db.transaction():
                            cursor = await self.db.execute(
                                """
                                UPDATE tasks SET callback_url = ?, callback_secret = ?, callback_status = 'pending'
                                WHERE id = ? AND status IN ('pending', 'downloading')
                                  AND (callback_url IS NULL OR callback_url = '' OR
                                       (callback_url = ? AND callback_secret IS ? AND callback_status = 'pending'))
                                """,
                                (url, secret, active_task.id, url, secret),
                            )
                        if cursor.rowcount != 1:
                            raise CallbackConflictError(
                                "Active task no longer accepts this webhook or has a different webhook configured"
                            )
                    logger.info(f"Found active task for video {video_id}: {active_task.id}")
                    response = await self._build_task_response(active_task)
                    response.message = "Task already in progress"
                    return response, False

            logger.info(
                f"{len(active_tasks)} active task(s) for video {video_id} do not cover remaining "
                f"need (need_audio={need_audio}/need_transcript={need_transcript}); "
                f"creating a new task instead of reusing any of them"
            )

        # 前置检查：在真正创建任务前，拦截已知不可下载的视频（直播/预约首播/不可用等）。
        # 位置刻意放在文件缓存命中检查、活跃任务去重之后——缓存命中和复用路径不应因此增加延迟。
        # 检查本身严格 fail-open：只有明确判定不可下载时才拒绝，其余一律放行。
        await self._precheck_video_downloadable(video_id, request)

        # Ensure video resource exists
        await self.db.get_or_create_video_resource(video_id)

        # Create new task with pre-filled existing resources
        task = Task(
            id=str(uuid4()),
            video_id=video_id,
            video_url=request.video_url,
            status=TaskStatus.PENDING,
            priority=request.priority,  # 使用用户指定的优先级
            include_audio=request.include_audio,
            include_transcript=request.include_transcript,
            # Pre-fill existing resources
            audio_file_id=existing_audio.id if existing_audio else None,
            transcript_file_id=existing_transcript.id if existing_transcript else None,
            reused_audio=existing_audio is not None,
            reused_transcript=existing_transcript is not None,
            callback_url=str(request.callback_url) if request.callback_url else None,
            callback_secret=request.callback_secret,
            callback_status=CallbackStatus.PENDING if request.callback_url else None,
            created_at=datetime.now(timezone.utc),
        )

        await self.db.create_task(task)

        # 计算队列优先级（基于用户优先级和任务类型）
        queue_priority = calculate_queue_priority(
            user_priority=task.priority,
            include_audio=task.include_audio,
            include_transcript=task.include_transcript,
        )

        logger.info(
            f"Created task {task.id} for video {video_id} "
            f"(user_priority={task.priority.value}, queue_priority={queue_priority}, "
            f"need_audio={need_audio}, need_transcript={need_transcript}, "
            f"reused_audio={task.reused_audio}, reused_transcript={task.reused_transcript})"
        )

        # Add to queue for worker
        self._enqueue(task.id, queue_priority)
        return await self._build_task_response(task), True

    async def _precheck_video_downloadable(
        self, video_id: str, request: CreateTaskRequest
    ) -> None:
        """
        创建任务前的前置校验：探测视频是否已知不可下载。

        复用 DownloaderManager.get_metadata()（先查 DB 永久缓存，未命中再按
        METADATA_PRIORITY 降级调用下载器）快速判断视频是否为直播/预约首播/
        已被删除/私享，从而在任务创建前就能给下游明确的失败反馈，而不必等到
        异步下载流程跑到元数据阶段才暴露。地区限制不在拦截范围内（详见
        _PRECHECK_REJECT_ERROR_CODES 的注释），fail-open 交给 worker 的完整
        下载降级链判定。

        缓存陈旧问题：get_metadata() 命中的 DB 缓存永久有效，若曾经探测到
        live/upcoming 并落库，直播结束变成可下载录像之后，缓存不会自动刷新——
        重新提交同一视频会永远读到过期的 live/upcoming 状态被拒。因此第一次
        读到缓存的 live/upcoming 时不直接拒绝，而是再强制刷新一次拿新鲜数据
        （_fetch_precheck_metadata），只有新鲜数据仍是 live/upcoming 才真正拒绝；
        刷新失败/超时同样 fail-open。已知的非 live/upcoming 状态（如 "none"）
        不会触发第二次调用（成本守护）。

        未知状态（Codex 第10轮问题1）：live_broadcast_content 也可能是 None——
        历史数据落库时字段缺失，或 tikhub 这类下载链路本身判定不了直播状态，
        None 不代表"确认非直播"。DownloaderManager.download_with_fallback 对
        None 本来就会强制刷新一次再判断（manager.py 438-450 行），precheck 必须
        对齐同一语义：把 None 和 live/upcoming 一样纳入触发二次确认的条件，
        否则缓存了未知状态的直播视频会被 precheck 直接放行。刷新后仍是 None
        （链上所有下载器都判定不了）同样 fail-open，交给 worker 侧兜底。

        Fail-open 设计：只有明确判定为不可下载时才拒绝；探测超时、下载器全部
        失败、或任何意外异常都视为“探测本身不可用”，直接放行，绝不能因为前置
        检查故障而降低服务可用性。整个探测过程（含可能的刷新）共用一个
        precheck_timeout 总预算，不会因为多了一次调用而翻倍。

        Args:
            video_id: YouTube 视频 ID。
            request: 原始建任务请求（用于取 video_url）。

        Raises:
            VideoNotDownloadableError: 视频被明确判定为不可下载。
        """
        if self.downloader_manager is None or not self.settings.precheck_enabled:
            return

        async def _fetch_precheck_metadata() -> Optional[dict]:
            """
            探测视频状态：默认走 DB 缓存；若缓存显示 live/upcoming，强制刷新一次
            拿新鲜数据再确认，避免"曾经直播过的视频永远 422"。与外层共用同一个
            wait_for 超时预算，不单独设超时。
            """
            assert self.downloader_manager is not None  # 上面已判空，narrow 类型
            metadata = await self.downloader_manager.get_metadata(
                video_url=request.video_url,
                video_id=video_id,
                # 内容级终态错误（VIDEO_UNAVAILABLE/VIDEO_PRIVATE/...）必须让
                # get_metadata 向上抛出，否则默认行为会把异常吞掉、返回 None，
                # 下面的 except DownloaderError 分支永远走不到，422 拦截失效。
                raise_content_errors=True,
            )
            if not metadata:
                return metadata

            live_status = metadata.get("live_broadcast_content")
            # 已知的非 live/upcoming 状态（如 "none"）直接放行，不触发第二次调用。
            # live/upcoming（疑似直播）或 None（未知，历史数据/判定不了的下载链路）
            # 都需要强制刷新一次拿新鲜数据再确认。
            if live_status is not None and live_status not in ("upcoming", "live"):
                return metadata

            logger.info(
                f"Precheck cache shows {'live/upcoming' if live_status else 'unknown (None)'} "
                f"live status for video {video_id} (status={live_status!r}), forcing refresh "
                f"to confirm current status before proceeding"
            )
            return await self.downloader_manager.get_metadata(
                video_url=request.video_url,
                video_id=video_id,
                force_refresh=True,
                raise_content_errors=True,
            )

        try:
            metadata = await asyncio.wait_for(
                _fetch_precheck_metadata(),
                timeout=self.settings.precheck_timeout,
            )
        except asyncio.TimeoutError:
            logger.warning(
                f"Precheck timed out for video {video_id} after "
                f"{self.settings.precheck_timeout}s, proceeding to create task (fail-open)"
            )
            return
        except DownloaderError as e:
            if e.error_code in _PRECHECK_REJECT_ERROR_CODES:
                logger.warning(
                    f"Precheck rejected video {video_id}: {e.error_code.value} - {e.message}"
                )
                raise VideoNotDownloadableError(
                    video_id=video_id, error_code=e.error_code, message=e.message
                ) from e
            logger.warning(
                f"Precheck metadata fetch raised non-blocking DownloaderError for video "
                f"{video_id}: {e.error_code.value} - {e.message}, proceeding to create task "
                f"(fail-open)"
            )
            return
        except Exception as e:
            # 包含 AllDownloadersFailed 之外的一切意外异常：网络错误、下载器内部 bug 等。
            # 前置检查的可用性绝不能拖累任务创建，一律 fail-open。
            logger.warning(
                f"Precheck metadata fetch failed unexpectedly for video {video_id}: "
                f"{type(e).__name__}: {e}, proceeding to create task (fail-open)"
            )
            return

        if not metadata:
            # 所有下载器都获取失败（get_metadata 内部已吞掉各下载器异常，返回 None）
            logger.warning(
                f"Precheck could not fetch metadata for video {video_id} "
                f"(all downloaders failed), proceeding to create task (fail-open)"
            )
            return

        live_status = metadata.get("live_broadcast_content")
        if live_status in ("upcoming", "live"):
            logger.warning(
                f"Precheck rejected video {video_id}: live broadcast (status={live_status})"
            )
            raise VideoNotDownloadableError(
                video_id=video_id,
                error_code=ErrorCode.VIDEO_LIVE_STREAM,
                message=(
                    f"Video is a live broadcast (status: {live_status}), "
                    "not available for download"
                ),
            )

    async def _build_cached_response(
        self,
        video_id: str,
        video_url: str,
        request: CreateTaskRequest,
        audio_file,
        transcript_file,
        audio_fallback: bool = False,
    ) -> TaskResponse:
        """
        Build response for cache hit (all resources exist).

        Args:
            video_id: YouTube video ID.
            video_url: Original video URL.
            request: Original request.
            audio_file: Existing audio FileRecord (or None).
            transcript_file: Existing transcript FileRecord (or None).
            audio_fallback: Whether audio is returned as fallback for missing transcript.

        Returns:
            TaskResponse with cached resources.
        """
        # Get video resource for metadata
        video_resource = await self.db.get_video_resource(video_id)

        # Build response
        now = datetime.now(timezone.utc)
        response = TaskResponse(
            task_id=None,  # No task created for cache hits
            cache_hit=True,  # Indicate this is a cache hit
            status=TaskStatus.COMPLETED,
            video_id=video_id,
            video_url=video_url,
            created_at=now,
            completed_at=now,
            message="Resources retrieved from cache",
            request=RequestModeResponse(
                include_audio=request.include_audio,
                include_transcript=request.include_transcript,
            ),
            result=ResultInfoResponse(
                has_transcript=transcript_file is not None,
                audio_fallback=audio_fallback,
                reused_audio=audio_file is not None if request.include_audio or audio_fallback else False,
                reused_transcript=transcript_file is not None if request.include_transcript else False,
            ),
        )

        # Add video info if available
        if video_resource and video_resource.video_info:
            info = video_resource.video_info
            response.video_info = VideoInfoResponse(
                title=info.title,
                author=info.author,
                channel_id=info.channel_id,
                duration=info.duration,
                description=info.description,
                upload_date=info.upload_date,
                view_count=info.view_count,
                thumbnail=info.thumbnail,
            )

        # Build files response
        audio_info = None
        # Include audio if requested OR if it's a fallback for missing transcript
        if audio_file and (request.include_audio or audio_fallback):
            # Generate URL with extension for better compatibility
            # Fallback to extension from filename if format field is empty
            audio_ext = audio_file.format or Path(audio_file.filename).suffix.lstrip(".") or "m4a"
            audio_info = FileInfoResponse(
                url=f"/api/v1/files/{audio_file.id}.{audio_ext}",
                size=audio_file.size,
                format=audio_file.format,
                bitrate=audio_file.quality,
            )

        transcript_info = None
        if transcript_file and request.include_transcript:
            # Generate URL with extension for better compatibility
            transcript_ext = transcript_file.format or "srt"
            transcript_info = FileInfoResponse(
                url=f"/api/v1/files/{transcript_file.id}.{transcript_ext}",
                size=transcript_file.size,
                format=transcript_file.format,
                language=transcript_file.language,
            )

        if audio_info or transcript_info:
            response.files = FilesResponse(
                audio=audio_info,
                transcript=transcript_info,
            )

        # Match the expiry of the first file returned to this request.
        if audio_info and audio_file:
            response.expires_at = audio_file.expires_at
        if response.expires_at is None and transcript_info and transcript_file:
            response.expires_at = transcript_file.expires_at

        return response

    async def get_task(self, task_id: str) -> Optional[TaskResponse]:
        """
        Get task by ID.

        Args:
            task_id: Task UUID.

        Returns:
            TaskResponse or None if not found.
        """
        task = await self.db.get_task(task_id)
        if not task:
            return None

        return await self._build_task_response(task)

    async def list_tasks(
        self,
        status: Optional[TaskStatus] = None,
        search: Optional[str] = None,
        created_after: Optional[datetime] = None,
        created_before: Optional[datetime] = None,
        limit: int = 20,
        offset: int = 0,
    ) -> TaskListResponse:
        """
        List tasks with pagination and optional filtering.

        Args:
            status: Filter by task status.
            search: Search keyword (matches video_id or video title).
            created_after: Filter tasks created after this datetime.
            created_before: Filter tasks created before this datetime.
            limit: Maximum number of results (max 100).
            offset: Number of results to skip.

        Returns:
            TaskListResponse with paginated results.
        """
        # Enforce limit
        limit = min(limit, 100)

        tasks, total = await self.db.list_tasks(
            status=status,
            search=search,
            created_after=created_after,
            created_before=created_before,
            limit=limit,
            offset=offset,
        )

        task_responses = []
        for task in tasks:
            response = await self._build_task_response(task)
            task_responses.append(response)

        return TaskListResponse(
            tasks=task_responses,
            total=total,
            limit=limit,
            offset=offset,
        )

    async def cancel_task(self, task_id: str) -> Optional[TaskResponse]:
        """
        Cancel a pending task.

        Only pending tasks can be cancelled. Tasks that are already
        downloading or completed cannot be cancelled.

        Args:
            task_id: Task UUID.

        Returns:
            TaskResponse or None if task not found.

        Raises:
            ValueError: If task cannot be cancelled.
        """
        async with self._queue_updates:
            if not await self.db.transition_pending_task(task_id, TaskStatus.CANCELLED):
                task = await self.db.get_task(task_id)
                if task is None:
                    return None
                raise ValueError(f"Cannot cancel task with status: {task.status.value}")
            self._task_queue.discard(task_id)
        logger.info(f"Task cancelled: {task_id}")

        task = await self.db.get_task(task_id)
        if task is None:
            return None
        response = await self._build_task_response(task)
        response.message = "Task cancelled successfully"
        return response

    def _enqueue(self, task_id: str, priority: int, sequence: int | None = None) -> None:
        seq = next(self._queue_sequence) if sequence is None else sequence
        self._task_queue.put_nowait((priority, seq, task_id))

    async def requeue_task(
        self, task_id: str, priority: int | None = None, sequence: int | None = None
    ) -> None:
        # Serialize re-queueing with cancellation, including when a retry timer expires.
        async with self._queue_updates:
            if priority is None:
                task = await self.db.get_task(task_id)
                if not task or task.status != TaskStatus.PENDING:
                    return
                priority = calculate_queue_priority(
                    user_priority=task.priority,
                    include_audio=task.include_audio,
                    include_transcript=task.include_transcript,
                )
            self._enqueue(task_id, priority, sequence)

    def requeue_many_nowait(self, entries: Iterable[QueueEntry]) -> None:
        # A row cancelled while out of the heap is skipped when popped.
        self._task_queue.requeue_many_nowait(entries)

    def track_scan_cancellations(self) -> AbstractContextManager[set[str]]:
        """Record tasks cancelled while a scan holds them outside the heap."""
        return self._task_queue.track_discards()

    def forget_in_flight(self, task_id: str) -> None:
        """Stop counting a task that was popped from the queue as unclaimed."""
        self._task_queue.remove_in_flight(task_id)

    def remember_in_flight(self, entry: QueueEntry) -> None:
        """Count a released task as popped pending work until it is requeued."""
        self._task_queue.add_in_flight(entry)

    async def get_next_task(self) -> Optional[Task]:
        item = await self.dequeue_task()
        return item[0] if item else None

    async def dequeue_task(self, *, wait: bool = True) -> tuple[Task, QueueEntry] | None:
        """Pop a pending task and its original scheduling key for ban deferral."""
        with self.track_scan_cancellations():
            while True:
                try:
                    if wait:
                        async with asyncio.timeout(1.0):
                            entry = await self._task_queue.get()
                    else:
                        entry = self._task_queue.get_nowait()
                except (TimeoutError, asyncio.QueueEmpty):
                    return None
                self._task_queue.task_done()
                self._task_queue.add_in_flight(entry)
                try:
                    task = await self.db.get_task(entry[2])
                except BaseException:
                    # The entry already left the heap; put it back before propagating.
                    self._task_queue.requeue_many_nowait([entry])
                    raise
                if task and task.status == TaskStatus.PENDING:
                    return task, entry
                self._task_queue.remove_in_flight(entry[2])

    # 恢复 pending 任务时每批拉取的数量。
    # 历史 bug：曾经硬编码 get_pending_tasks(limit=100) 单次拉取，堆积超过
    # 100 条时超出部分永远恢复不到队列里，导致任务静默卡死。现在改为以此
    # 批大小循环分页拉取，直到取完全部 pending 任务为止，不再有隐藏上限。
    _RESTORE_BATCH_SIZE = 100

    async def restore_pending_tasks(self) -> int:
        """
        Restore pending tasks to queue after restart.

        分批循环拉取全部 pending 任务（而非一次性限量拉取），保持
        get_pending_tasks 现有的排序语义（created_at ASC），确保堆积
        再多任务也能被完整恢复入队，不会有任务被静默遗漏。

        Returns:
            Number of tasks restored.
        """
        count = 0
        offset = 0

        while True:
            tasks = await self.db.get_pending_tasks(
                limit=self._RESTORE_BATCH_SIZE, offset=offset
            )
            if not tasks:
                break

            for task in tasks:
                # 启动时恢复的任务，重新计算队列优先级
                queue_priority = calculate_queue_priority(
                    user_priority=task.priority,
                    include_audio=task.include_audio,
                    include_transcript=task.include_transcript,
                )
                self._enqueue(task.id, queue_priority)
                count += 1

            offset += len(tasks)

            # 本批数量小于批大小，说明已经是最后一批，无需再查询
            if len(tasks) < self._RESTORE_BATCH_SIZE:
                break

        if count > 0:
            logger.info(f"Restored {count} pending tasks to queue")

        return count

    async def _build_task_response(self, task: Task) -> TaskResponse:
        """
        Build TaskResponse from Task model.

        Args:
            task: Task database model.

        Returns:
            TaskResponse API model.
        """
        # Base response
        response = TaskResponse(
            task_id=task.id,
            status=task.status,
            video_id=task.video_id,
            video_url=task.video_url,
            priority=task.priority,  # 包含任务优先级
            created_at=task.created_at or datetime.now(timezone.utc),
            started_at=task.started_at,
            completed_at=task.completed_at,
            request=RequestModeResponse(
                include_audio=task.include_audio,
                include_transcript=task.include_transcript,
            ),
        )

        # Add queue position for pending tasks
        if task.status == TaskStatus.PENDING:
            breaker = self.ip_ban_breaker
            if breaker is not None and breaker.get_current_level() != IPBanLevel.NORMAL:
                # With a ban active no pending task has a reliable rank, even a
                # subtitle-only one: probe eligibility can still change the order.
                return response
            position = self._task_queue.position(task.id)
            response.position = position
            if position is None:
                return response
            # Estimate wait time based on task type
            # 字幕任务使用短间隔估算，音频/混合任务使用长间隔估算
            if not task.include_audio and task.include_transcript:
                avg_interval = (
                    self.settings.transcript_interval_min + self.settings.transcript_interval_max
                ) / 2
            else:
                avg_interval = (
                    self.settings.audio_interval_min + self.settings.audio_interval_max
                ) / 2
            response.estimated_wait = int(position * avg_interval)
        # Add progress for downloading tasks
        elif task.status == TaskStatus.DOWNLOADING:
            response.progress = task.progress

        # Add video info and files for completed tasks
        elif task.status == TaskStatus.COMPLETED:
            # Get video resource for metadata
            video_resource = await self.db.get_video_resource(task.video_id)
            if video_resource and video_resource.video_info:
                info = video_resource.video_info
                response.video_info = VideoInfoResponse(
                    title=info.title,
                    author=info.author,
                    channel_id=info.channel_id,
                    duration=info.duration,
                    description=info.description,
                    upload_date=info.upload_date,
                    view_count=info.view_count,
                    thumbnail=info.thumbnail,
                )

            # Build result info
            # Determine has_transcript based on whether transcript file exists
            has_transcript = task.transcript_file_id is not None
            # audio_fallback: requested transcript only but got audio instead
            audio_fallback = (
                not task.include_audio
                and task.include_transcript
                and task.audio_file_id is not None
                and task.transcript_file_id is None
            )

            response.result = ResultInfoResponse(
                has_transcript=has_transcript,
                audio_fallback=audio_fallback,
                reused_audio=task.reused_audio,
                reused_transcript=task.reused_transcript,
            )

            # Get file info
            audio_file = None
            transcript_file = None

            if task.audio_file_id:
                audio_file = await self.db.get_file(task.audio_file_id)
            if task.transcript_file_id:
                transcript_file = await self.db.get_file(task.transcript_file_id)

            response.files = build_files_response(
                audio_file,
                transcript_file,
                audio_url=lambda file: (
                    f"/api/v1/files/{file.id}."
                    f"{file.format or Path(file.filename).suffix.lstrip('.') or 'm4a'}"
                ),
                transcript_url=lambda file: (
                    f"/api/v1/files/{file.id}.{file.format or 'srt'}"
                ),
                default_transcript_format="srt",
            )

            # Set expiry
            if audio_file:
                response.expires_at = audio_file.expires_at
            elif transcript_file:
                response.expires_at = transcript_file.expires_at

        # Add error info for failed tasks
        elif task.status == TaskStatus.FAILED:
            if task.error_code:
                response.error = ErrorInfoResponse(
                    code=task.error_code,
                    message=task.error_message or "Unknown error",
                    retry_count=task.retry_count,
                )

        return response
