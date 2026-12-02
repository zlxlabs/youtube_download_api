"""
TikHub API 下载器实现。

使用 TikHub 的 YouTube API 获取视频信息和下载链接。
"""

import asyncio
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Optional
from urllib.parse import parse_qs, urlparse

import httpx
from cachetools import TTLCache

from src.config import Settings
from src.core.downloader import DownloadCancelledError
from src.db.models import ErrorCode
from src.downloaders.base import BaseDownloader
from src.downloaders.exceptions import DownloaderError, DownloaderNotAvailable
from src.downloaders.models import DownloaderResult, DownloaderType, VideoMetadata
from src.utils.logger import logger


# TikHub API endpoints
TIKHUB_BASE_URL = "https://api.tikhub.io/api/v1/youtube/web"
TIKHUB_VIDEO_INFO_ENDPOINT = f"{TIKHUB_BASE_URL}/get_video_info"


class TikHubDownloader(BaseDownloader):
    """
    TikHub API 下载器实现。

    使用 TikHub API 获取视频元数据和直链下载音频。
    优点：稳定性高，不受 YouTube 限流影响。
    缺点：需要付费 API（0.002$/次）。
    """

    def __init__(self, settings: Settings):
        """
        初始化 TikHub 下载器。

        Args:
            settings: 应用配置
        """
        self.settings = settings
        self.api_key = settings.tikhub_api_key

        # 配置 httpx 客户端
        # - 启用自动重定向（YouTube 音频链接有 302）
        # - 设置合理的超时（连接 30s，读取 5 分钟）
        # - 增加连接池限制
        self.client = httpx.AsyncClient(
            timeout=httpx.Timeout(30.0, read=300.0),  # 连接 30s，读取 5 分钟
            follow_redirects=True,
            limits=httpx.Limits(max_keepalive_connections=5, max_connections=10),
        )

        logger.debug(
            f"[tikhub] HTTP client initialized: "
            f"timeout=(connect=30s, read=300s), follow_redirects=True"
        )

        # API 响应缓存
        # 目的：避免短期内重复 API 调用（节省成本）
        # 使用场景：人工上传后立即下载，可复用下载链接
        # TTL：3小时（保守值，YouTube 链接通常 6-12 小时有效）
        # 条目结构：{"caps": frozenset({"audio"/"transcript"}), "data": 响应数据}。
        # caps 记录该响应实际包含的数据维度，复用前必须做超集判定（见
        # _fetch_video_info），防止元数据缓存被串用给音频/字幕请求（#38 D1）。
        cache_ttl_hours = getattr(settings, "tikhub_cache_ttl_hours", 3)
        self._api_cache: TTLCache[str, dict[str, Any]] = TTLCache(
            maxsize=100,  # 最多缓存 100 个视频
            ttl=cache_ttl_hours * 3600,  # 转换为秒
        )

        logger.info(
            f"[tikhub] API cache initialized: "
            f"maxsize=100, ttl={cache_ttl_hours}h"
        )

    @property
    def name(self) -> str:
        """下载器名称。"""
        return "tikhub"

    @property
    def downloader_type(self) -> DownloaderType:
        """下载器类型。"""
        return DownloaderType.TIKHUB

    @property
    def is_available(self) -> bool:
        """
        检查下载器是否可用。

        需要配置 TIKHUB_API_KEY。
        """
        return bool(self.api_key)

    async def download_resources(
        self,
        video_url: str,
        video_id: str,
        output_dir: Path,
        include_audio: bool = True,
        include_transcript: bool = True,
    ) -> DownloaderResult:
        """
        下载视频音频和字幕。

        Args:
            video_url: YouTube 视频 URL
            video_id: YouTube 视频 ID
            output_dir: 输出目录（临时目录）
            include_audio: 是否下载音频
            include_transcript: 是否获取字幕

        Returns:
            DownloaderResult 包含下载结果

        Raises:
            DownloaderNotAvailable: 如果 API key 未配置
            DownloaderError: 下载失败时抛出
        """
        if not self.is_available:
            raise DownloaderNotAvailable(self.name, "API key not configured")

        logger.info(
            f"[tikhub] Downloading {video_id}: audio={include_audio}, transcript={include_transcript}"
        )

        try:
            # 1. 获取视频信息和资源链接
            logger.debug("[tikhub] Step 1: Fetching video info from TikHub API...")
            video_data = await self._fetch_video_info(
                video_id, include_audio=include_audio, include_transcript=include_transcript
            )
            logger.debug("[tikhub] Step 1: Video info fetched successfully")

            # 2. 解析视频元数据
            logger.debug("[tikhub] Step 2: Parsing video metadata...")
            video_metadata = self._parse_video_metadata(video_data, video_id)
            logger.debug(f"[tikhub] Step 2: Metadata parsed - title: {video_metadata.title}")

            # 3. 下载音频（如果需要）
            audio_path = None
            if include_audio:
                logger.debug("[tikhub] Step 3: Selecting audio URL...")
                audio_url = self._select_audio_url(video_data)
                if audio_url:
                    # 使用分段下载避免大文件长时间无响应
                    logger.info("[tikhub] Using chunked download (range) for reliability")
                    logger.debug("[tikhub] Step 3: Starting audio download...")
                    audio_path = await self._download_audio_chunked(
                        audio_url, output_dir, video_id
                    )
                    logger.debug(f"[tikhub] Step 3: Audio downloaded to {audio_path}")
                else:
                    raise DownloaderError(
                        message="No audio URL available",
                        error_code=ErrorCode.DOWNLOAD_FAILED,
                        downloader=self.name,
                    )

            # 4. 下载字幕（如果需要）。探测或转换失败时保持 None（未确认），
            # 不得让 worker 将失败作为「确认无字幕」写入 SQLite。
            transcript_path = None
            has_transcript = None
            transcript_error: Optional[str] = None
            transcript_error_code: Optional[str] = None
            partial_success = False
            if include_transcript:
                try:
                    subtitle_info = self._select_subtitle(video_data)
                    if subtitle_info is None:
                        has_transcript = False
                        logger.info(
                            "[tikhub] No subtitle track listed by upstream "
                            "(transcript confirmed absent)"
                        )
                    else:
                        transcript_path = await self._download_subtitle(
                            subtitle_info, output_dir, video_id
                        )
                        has_transcript = True
                except DownloaderError as sub_err:
                    logger.error(
                        f"[tikhub] Subtitle request failed for {video_id} "
                        f"(has_transcript unknown): {sub_err.message}"
                    )
                    if audio_path is None:
                        raise
                    transcript_error = sub_err.message
                    transcript_error_code = sub_err.error_code.value
                    partial_success = True

            logger.info(
                f"[tikhub] Download completed: audio={audio_path}, transcript={transcript_path}"
            )

            return DownloaderResult(
                success=True,
                downloader=self.name,
                video_metadata=video_metadata,
                audio_path=audio_path,
                transcript_path=transcript_path,
                has_transcript=has_transcript,
                partial_success=partial_success,
                transcript_error=transcript_error,
                transcript_error_code=transcript_error_code,
            )

        except DownloadCancelledError:
            # 下载取消异常直接向上抛出
            raise

        except DownloaderError:
            # 已经是 DownloaderError，直接抛出
            raise

        except httpx.HTTPStatusError as e:
            # HTTP 错误
            status_code = e.response.status_code
            error_msg = f"HTTP {status_code}: {e.response.text[:200]}"
            logger.error(f"[tikhub] HTTP error: {error_msg}")

            # 判断错误类型
            if status_code == 401:
                error_code = ErrorCode.DOWNLOAD_FAILED
                msg = "Authentication failed (invalid API key)"
            elif status_code == 403:
                error_code = ErrorCode.RATE_LIMITED
                msg = "Access forbidden (HTTP 403)"
            elif status_code == 429:
                error_code = ErrorCode.RATE_LIMITED
                msg = "API rate limit exceeded (HTTP 429)"
            else:
                error_code = ErrorCode.DOWNLOAD_FAILED
                msg = error_msg

            # 403 错误表示本地 IP 问题，不应该尝试其他下载器
            stop_fallback = (status_code == 403)
            if stop_fallback:
                logger.warning(
                    f"[tikhub] HTTP 403 detected - local IP issue, "
                    f"will not try other downloaders"
                )

            raise DownloaderError(
                message=msg,
                error_code=error_code,
                downloader=self.name,
                http_status_code=status_code,
                stop_fallback=stop_fallback,
            ) from e

        except httpx.TimeoutException as e:
            # 超时错误
            logger.error(f"[tikhub] Request timeout: {e}")
            raise DownloaderError(
                message="API request timeout",
                error_code=ErrorCode.NETWORK_ERROR,
                downloader=self.name,
            ) from e

        except httpx.ConnectError as e:
            # 连接错误（网络不可达、DNS 失败等）
            # 这类错误通常是临时性的，应该重试而不是立即降级
            error_msg = str(e) if str(e) else "Network unreachable"
            logger.error(f"[tikhub] Connection failed: {error_msg}", exc_info=True)
            raise DownloaderError(
                message=f"Connection failed: {error_msg}",
                error_code=ErrorCode.NETWORK_ERROR,
                downloader=self.name,
            ) from e

        except Exception as e:
            # 其他未预期错误
            error_msg = str(e) if str(e) else repr(e)
            logger.error(
                f"[tikhub] Unexpected error: {type(e).__name__}: {error_msg}",
                exc_info=True  # 打印完整堆栈
            )
            raise DownloaderError(
                message=f"{type(e).__name__}: {error_msg}" if error_msg else type(e).__name__,
                error_code=ErrorCode.DOWNLOAD_FAILED,
                downloader=self.name,
            ) from e

    async def _fetch_video_info(
        self,
        video_id: str,
        include_audio: bool = True,
        include_transcript: bool = True,
    ) -> dict[str, Any]:
        """
        从 TikHub API 获取视频信息（带缓存）。

        缓存策略：
        - 缓存 key: video_id；条目同时记录该响应覆盖的能力维度
          （audio=audios 直链 / transcript=subtitles 轨道列表；title 等基础元数据
          每次请求都会返回，不作为维度）
        - 复用判定：超集复用——仅当缓存条目的能力集合覆盖本次请求的全部能力时
          才命中；否则重新携带完整参数请求 TikHub。写回时保留并发请求已缓存的
          更强条目。前置 fetch_metadata（include_audio=False, include_transcript=False）写入的
          纯元数据缓存不允许被音频/字幕请求命中（#38 D1）
        - TTL: 3小时（YouTube 链接通常 6-12 小时有效）
        - 目的：避免短期内重复 API 调用，节省成本

        Args:
            video_id: YouTube 视频 ID
            include_audio: 是否请求音频信息
            include_transcript: 是否请求字幕信息

        Returns:
            TikHub API 返回的视频数据

        Raises:
            httpx.HTTPStatusError: HTTP 错误
            DownloaderError: API 返回错误
        """
        # 1. 检查缓存（超集复用：缓存能力必须覆盖本次请求的全部能力维度）
        requested_caps = self._capability_set(include_audio, include_transcript)
        cached_entry = self._api_cache.get(video_id)
        if cached_entry is not None and cached_entry["caps"] >= requested_caps:
            logger.info(
                f"[tikhub] API cache hit: {video_id} "
                f"(cached_caps={sorted(cached_entry['caps'])}, "
                f"requested_caps={sorted(requested_caps)})"
            )
            cached_data: dict[str, Any] = cached_entry["data"]
            return cached_data
        if cached_entry is not None:
            logger.info(
                f"[tikhub] API cache capability miss: {video_id} "
                f"(cached_caps={sorted(cached_entry['caps'])}, "
                f"requested_caps={sorted(requested_caps)}), refetching"
            )

        # 2. 缓存未命中，调用 API
        logger.debug(f"[tikhub] API cache miss, calling API: {video_id}")

        # TikHub API requires at least one resource type; if both audio/transcript
        # are false (metadata-only), request videos=true to avoid 400.
        videos_param = "true" if (not include_audio and not include_transcript) else "false"
        params = {
            "video_id": video_id,
            "url_access": "normal",  # 包含音视频直链
            "lang": "zh-CN",
            "videos": videos_param,
            "audios": "auto" if include_audio else "false",
            "subtitles": "true" if include_transcript else "false",
            "related": "false",  # 不需要相关视频
        }

        headers = {
            "accept": "application/json",
            "Authorization": f"Bearer {self.api_key}",
        }

        logger.debug(f"[tikhub] Fetching video info: {video_id}")

        response = await self.client.get(
            TIKHUB_VIDEO_INFO_ENDPOINT,
            params=params,
            headers=headers,
        )

        response.raise_for_status()

        data = response.json()

        # 检查 API 响应
        if data.get("code") != 200:
            error_msg = data.get("message", "Unknown error")
            raise DownloaderError(
                message=f"TikHub API error: {error_msg}",
                error_code=ErrorCode.DOWNLOAD_FAILED,
                downloader=self.name,
            )

        video_data: dict[str, Any] = data.get("data", {})

        # 只有完整的字幕目录（包括明确为空）才覆盖字幕能力。
        response_caps = requested_caps
        if include_transcript and self._subtitle_directory_error(video_data) is not None:
            response_caps = requested_caps - {"transcript"}

        # 并发请求可能已在等待 HTTP 响应期间缓存了严格超集；get 忽略过期条目。
        existing_entry = self._api_cache.get(video_id)
        if existing_entry is None or not (existing_entry["caps"] > response_caps):
            self._api_cache[video_id] = {"caps": response_caps, "data": video_data}
            logger.debug(
                f"[tikhub] API response cached: {video_id} (caps={sorted(response_caps)})"
            )

        return video_data

    @staticmethod
    def _capability_set(include_audio: bool, include_transcript: bool) -> frozenset[str]:
        """
        把 include_* 请求参数映射为数据能力维度集合。

        title/channel 等基础元数据任何参数组合都会返回，不构成维度；
        audios 直链与 subtitles 轨道列表只在对应参数开启时才出现在响应中。
        """
        caps: set[str] = set()
        if include_audio:
            caps.add("audio")
        if include_transcript:
            caps.add("transcript")
        return frozenset(caps)

    def _parse_video_metadata(
        self, video_data: dict[str, Any], video_id: str
    ) -> VideoMetadata:
        """
        解析 TikHub 返回的视频元数据。

        Args:
            video_data: TikHub API 返回的数据
            video_id: 视频 ID

        Returns:
            VideoMetadata 对象
        """
        channel = video_data.get("channel", {})

        return VideoMetadata(
            video_id=video_id,
            title=video_data.get("title"),
            author=channel.get("name"),
            channel_id=channel.get("id"),
            duration=video_data.get("lengthSeconds"),
            description=video_data.get("description"),
            upload_date=None,  # TikHub 不提供此字段
            view_count=video_data.get("viewCount"),
            thumbnail=self._select_thumbnail(video_data.get("thumbnails", [])),
            source_downloader=self.name,
        )

    def _select_thumbnail(self, thumbnails: list[dict]) -> Optional[str]:
        """选择最佳缩略图 URL。"""
        if not thumbnails:
            return None

        # 选择最大分辨率的缩略图
        best = max(thumbnails, key=lambda t: t.get("width", 0) * t.get("height", 0))
        return best.get("url")

    def _select_audio_url(self, video_data: dict[str, Any]) -> Optional[str]:
        """
        选择最佳音频 URL。

        优先选择 M4A 格式，128kbps 左右。

        Args:
            video_data: TikHub API 返回的数据

        Returns:
            音频 URL，如果没有则返回 None
        """
        audios = video_data.get("audios", {})
        if audios.get("errorId") != "Success":
            logger.warning(f"[tikhub] Audio not available: {audios.get('errorId')}")
            return None

        items = audios.get("items", [])
        if not items:
            return None

        # 筛选 M4A 格式，非 DRC
        m4a_items = [
            item
            for item in items
            if item.get("extension") == "m4a" and not item.get("isDrc", False)
        ]

        if not m4a_items:
            # 如果没有 M4A，选择第一个可用的
            logger.warning("[tikhub] No M4A format available, using first available")
            fallback_url: Optional[str] = items[0].get("url")
            return fallback_url

        # 选择最接近 128kbps 的（假设 size 与 bitrate 成正比）
        # TikHub 返回的 m4a 通常是固定码率
        selected = m4a_items[0]

        logger.info(
            f"[tikhub] Selected audio: {selected.get('extension')} "
            f"{selected.get('sizeText')} "
            f"(DRC={selected.get('isDrc', False)})"
        )

        selected_url: Optional[str] = selected.get("url")
        return selected_url

    @staticmethod
    def _subtitle_directory_error(video_data: dict[str, Any]) -> Optional[str]:
        """返回目录探测未完成的原因；完整的空列表也返回 None。"""
        subtitles = video_data.get("subtitles")
        if not isinstance(subtitles, dict):
            return "subtitles missing or not an object"
        if subtitles.get("errorId") != "Success":
            return f"errorId={subtitles.get('errorId')!r}"
        items = subtitles.get("items")
        if not isinstance(items, list):
            return "subtitles.items missing or not a list"
        if any(not isinstance(item, dict) for item in items):
            return "subtitles.items contains a non-object entry"
        return None

    def _select_subtitle(self, video_data: dict[str, Any]) -> Optional[dict]:
        """
        选择最佳字幕。

        优先级：中文 > 英文。

        Args:
            video_data: TikHub API 返回的数据

        Returns:
            字幕信息字典，仅在上游明确返回空列表时返回 None。

        Raises:
            DownloaderError: 字幕目录探测未完成。
        """
        reason = self._subtitle_directory_error(video_data)
        if reason is not None:
            raise DownloaderError(
                message=f"Subtitle directory probe incomplete: {reason}",
                error_code=ErrorCode.DOWNLOAD_FAILED,
                downloader=self.name,
            )

        items: list[dict[str, Any]] = video_data["subtitles"]["items"]
        if not items:
            return None

        # 优先级：zh -> en -> 其他
        priority_codes = ["zh", "en"]

        for code in priority_codes:
            for item in items:
                if item.get("code") == code:
                    logger.info(f"[tikhub] Selected subtitle: {code}")
                    return item

        # 如果没有优先语言，选择第一个
        logger.info(f"[tikhub] Selected subtitle: {items[0].get('code')} (fallback)")
        return items[0]

    def _build_media_headers(self) -> dict[str, str]:
        """构建媒体下载请求头，模拟浏览器以提高稳定性。"""
        return {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/120.0.0.0 Safari/537.36"
            ),
            "Accept": "*/*",
            "Accept-Language": "en-US,en;q=0.9",
            "Accept-Encoding": "identity",
            "Origin": "https://www.youtube.com",
            "Referer": "https://www.youtube.com/",
        }

    def _get_url_param(self, url: str, name: str) -> Optional[str]:
        """提取 URL 查询参数。"""
        try:
            query = urlparse(url).query
            values = parse_qs(query).get(name)
            if values:
                return values[0]
        except Exception:
            return None
        return None

    def _log_url_ip_hint(self, audio_url: str) -> None:
        """记录 URL 中的 ip 参数，辅助排查 403/连接失败。"""
        ip_value = self._get_url_param(audio_url, "ip")
        if not ip_value:
            return
        logger.warning(f"[tikhub] URL ip param: {ip_value}")
        if ":" in ip_value:
            logger.warning(
                "[tikhub] URL ip param is IPv6; ensure IPv6 egress is available"
            )

    def _parse_content_range_total(self, content_range: str) -> Optional[int]:
        """
        解析 Content-Range 的总大小。

        格式: bytes start-end/total
        """
        if not content_range or "/" not in content_range:
            return None
        total_part = content_range.split("/")[-1].strip()
        return int(total_part) if total_part.isdigit() else None

    async def _download_audio_chunked(
        self, audio_url: str, output_dir: Path, video_id: str
    ) -> Path:
        """
        分段下载音频文件（Range 请求）。

        通过小块 Range 请求绕过长连接下载过慢的问题。
        """
        output_path = output_dir / f"{video_id}.m4a"
        temp_path = output_dir / f"{video_id}.m4a.part"
        output_path.parent.mkdir(parents=True, exist_ok=True)

        logger.info("[tikhub] Using chunked download method (range)")
        logger.info(f"[tikhub] Full download URL:\n{audio_url}")

        timeout = httpx.Timeout(30.0, read=120.0)
        range_size = 1024 * 1024  # 1MB
        stream_chunk_size = 65536
        headers = self._build_media_headers()

        downloaded = 0
        total_size: Optional[int] = None
        last_log_percent = -1

        def log_progress() -> None:
            nonlocal last_log_percent
            if not total_size:
                return
            percent = int(downloaded / total_size * 100)
            if percent >= last_log_percent + 10 or downloaded >= total_size:
                logger.info(
                    f"[tikhub] Progress: {downloaded / 1024 / 1024:.1f}MB "
                    f"/ {total_size / 1024 / 1024:.1f}MB ({percent}%)"
                )
                last_log_percent = percent

        async def fetch_range(
            start: int, end: int, file_obj
        ) -> tuple[int, Optional[int], int]:
            nonlocal downloaded
            range_header = f"bytes={start}-{end}"
            request_headers = {**headers, "Range": range_header}
            async with self.client.stream(
                "GET", audio_url, headers=request_headers, timeout=timeout
            ) as response:
                if response.status_code == 416:
                    return 0, total_size, response.status_code
                response.raise_for_status()

                response_total = None
                if response.status_code == 206:
                    response_total = self._parse_content_range_total(
                        response.headers.get("content-range", "")
                    )
                elif response.status_code == 200:
                    content_length = response.headers.get("content-length")
                    if content_length and content_length.isdigit():
                        response_total = int(content_length)

                bytes_written = 0
                async for chunk in response.aiter_bytes(chunk_size=stream_chunk_size):
                    if not chunk:
                        continue
                    bytes_written += len(chunk)
                    file_obj.write(chunk)
                    downloaded += len(chunk)
                return bytes_written, response_total, response.status_code

        class _FallbackToSimple(Exception):
            """Signal to retry download without Range."""

        try:
            completed_full = False
            status_code: Optional[int]
            with open(temp_path, "wb") as f:
                try:
                    bytes_written, total_size, status_code = await fetch_range(
                        0, range_size - 1, f
                    )
                except httpx.HTTPStatusError as e:
                    status_code = e.response.status_code if e.response else None
                    if status_code == 403:
                        logger.warning(
                            "[tikhub] Range request rejected with 403, "
                            "trying non-range download once"
                        )
                        self._log_url_ip_hint(audio_url)
                        raise _FallbackToSimple from e
                    raise

                if status_code == 200:
                    logger.info(
                        f"[tikhub] Full response received: {downloaded / 1024 / 1024:.1f}MB"
                    )
                    completed_full = True
                else:
                    if total_size is None:
                        raise DownloaderError(
                            message="Range response missing Content-Range",
                            error_code=ErrorCode.NETWORK_ERROR,
                            downloader=self.name,
                        )

                    log_progress()

                    while downloaded < total_size:
                        start = downloaded
                        end = min(start + range_size - 1, total_size - 1)

                        bytes_written, _, status_code = await fetch_range(start, end, f)
                        if status_code == 416 or bytes_written == 0:
                            break

                        log_progress()

            if completed_full or (total_size and downloaded >= total_size):
                temp_path.replace(output_path)
                logger.info(f"[tikhub] File saved to: {output_path.name}")
                return output_path

            raise DownloaderError(
                message="Audio download incomplete",
                error_code=ErrorCode.NETWORK_ERROR,
                downloader=self.name,
            )

        except _FallbackToSimple:
            if temp_path.exists():
                temp_path.unlink()
            return await self._download_audio_simple(audio_url, output_dir, video_id)

        except httpx.ConnectError as e:
            self._log_url_ip_hint(audio_url)
            error_msg = str(e) if str(e) else "ConnectError (no detail)"
            logger.error(
                f"[tikhub] Chunked download failed: ConnectError: {error_msg}",
                exc_info=True,
            )
            raise DownloaderError(
                message=(
                    "Audio download failed: ConnectError "
                    "(check outbound connectivity to googlevideo.com)"
                ),
                error_code=ErrorCode.NETWORK_ERROR,
                downloader=self.name,
            ) from e

        except Exception as e:
            error_msg = str(e) if str(e) else repr(e)
            logger.error(
                f"[tikhub] Chunked download failed: {type(e).__name__}: {error_msg}",
                exc_info=True  # 打印完整堆栈
            )
            raise DownloaderError(
                message=f"Audio download failed: {type(e).__name__}: {error_msg}",
                error_code=ErrorCode.NETWORK_ERROR,
                downloader=self.name,
            ) from e

    async def _download_audio_simple(
        self, audio_url: str, output_dir: Path, video_id: str
    ) -> Path:
        """
        简单下载方式（非流式，一次性读取全部内容）。

        用于调试或作为流式下载的备选方案。
        """
        output_path = output_dir / f"{video_id}.m4a"
        output_path.parent.mkdir(parents=True, exist_ok=True)

        logger.info(f"[tikhub] Using simple download method (non-streaming)")
        logger.info(f"[tikhub] Full download URL:\n{audio_url}")

        try:
            timeout = httpx.Timeout(30.0, read=300.0)
            headers = self._build_media_headers()

            # 一次性下载全部内容
            logger.info("[tikhub] Sending GET request...")
            response = await self.client.get(audio_url, headers=headers, timeout=timeout)
            response.raise_for_status()

            logger.info(f"[tikhub] Got response: {response.status_code}, size: {len(response.content) / 1024 / 1024:.1f}MB")

            # 写入文件
            output_path.write_bytes(response.content)

            logger.info(f"[tikhub] File saved to: {output_path.name}")
            return output_path

        except httpx.HTTPStatusError as e:
            status_code = e.response.status_code
            logger.error(
                f"[tikhub] Simple download failed: HTTP {status_code}",
                exc_info=True
            )

            # 403 错误表示本地 IP 问题，不应该尝试其他下载器
            stop_fallback = (status_code == 403)
            if stop_fallback:
                logger.warning(
                    f"[tikhub] HTTP 403 detected during simple audio download - local IP issue, "
                    f"will not try other downloaders"
                )

            raise DownloaderError(
                message=f"Audio download failed: HTTP {status_code}",
                error_code=ErrorCode.NETWORK_ERROR,
                downloader=self.name,
                http_status_code=status_code,
                stop_fallback=stop_fallback,
            ) from e

        except Exception as e:
            error_msg = str(e) if str(e) else repr(e)
            logger.error(
                f"[tikhub] Simple download failed: {type(e).__name__}: {error_msg}",
                exc_info=True
            )
            raise DownloaderError(
                message=f"Audio download failed: {type(e).__name__}: {error_msg}",
                error_code=ErrorCode.NETWORK_ERROR,
                downloader=self.name,
            ) from e

    async def _download_subtitle(
        self, subtitle_info: dict, output_dir: Path, video_id: str
    ) -> Optional[Path]:
        """
        下载字幕文件。

        TikHub 返回的是字幕 URL，需要下载并转换为 SRT 格式。

        失败语义（#38 D2）：字幕轨存在但拉取/转换失败时抛出 DownloaderError，
        调用方仅在音频已交付时保留 None（未确认）并返回部分成功，否则直接上抛；
        本方法绝不返回 None 把失败折叠成「无字幕」。

        Args:
            subtitle_info: 字幕信息字典
            output_dir: 输出目录
            video_id: 视频 ID（用于文件名）

        Returns:
            下载的文件路径

        Raises:
            DownloaderError: 字幕轨缺少 URL、拉取或转换失败
        """
        subtitle_url = subtitle_info.get("url")
        if not subtitle_url:
            raise DownloaderError(
                message="Subtitle track has no download URL",
                error_code=ErrorCode.DOWNLOAD_FAILED,
                downloader=self.name,
            )

        lang = subtitle_info.get("code", "unknown")
        output_path = output_dir / f"{video_id}.{lang}.srt"
        output_path.parent.mkdir(parents=True, exist_ok=True)

        logger.info(f"[tikhub] Downloading subtitle ({lang}): {subtitle_url[:80]}...")

        try:
            # TikHub 字幕 URL 指向 YouTube 的 timedtext API，返回 JSON3 格式
            # 需要使用 TikHub 的字幕转换 API
            from src.services.tikhub_service import TikHubService

            tikhub_service = TikHubService(self.settings)
            success = await tikhub_service.fetch_subtitle(
                subtitle_url=subtitle_url,
                output_path=output_path,
                output_format="srt",
            )

            if not success:
                raise DownloaderError(
                    message="Subtitle fetch failed via TikHub conversion API",
                    error_code=ErrorCode.DOWNLOAD_FAILED,
                    downloader=self.name,
                )

            logger.info(f"[tikhub] Subtitle saved to: {output_path}")
            return output_path

        except DownloaderError:
            raise

        except Exception as e:
            logger.error(
                f"[tikhub] Subtitle download failed unexpectedly: "
                f"{type(e).__name__}: {e}"
            )
            raise DownloaderError(
                message=f"Subtitle download failed: {type(e).__name__}: {e}",
                error_code=ErrorCode.DOWNLOAD_FAILED,
                downloader=self.name,
            ) from e

    def should_retry(self, error: Exception) -> bool:
        """
        判断错误是否应该重试当前下载器。

        TikHub 是付费 API，大部分错误不应该重试而应该降级。

        Args:
            error: 捕获的异常

        Returns:
            True 表示应该重试，False 表示应该降级
        """
        # 取消错误不重试
        if isinstance(error, DownloadCancelledError):
            return False

        # 检查错误码
        if isinstance(error, DownloaderError):
            error_code = error.error_code

            # TikHub API 的错误通常应该降级而不是重试
            # 因为是付费服务，重试不会改善结果，反而浪费配额
            # 唯一例外：真正的网络超时（而不是 HTTP 错误）
            if error_code == ErrorCode.NETWORK_ERROR:
                # 检查是否是 HTTP 错误（如 302, 403 等）
                # 这些应该降级，因为重试不会解决问题
                error_msg = str(error.message).lower()
                if any(keyword in error_msg for keyword in ["http", "redirect", "status"]):
                    logger.debug(f"[tikhub] HTTP error detected, will fallback instead of retry")
                    return False

                # 真正的网络超时可以重试一次
                return True

            # 其他错误降级
            return False

        # 默认：降级
        return False

    def should_trigger_circuit_breaker(self, error: Exception) -> bool:
        """
        判断错误是否应该触发熔断器。

        API 配额用尽、认证失败等应该触发熔断器。

        Args:
            error: 捕获的异常

        Returns:
            True 表示应该计入熔断器，False 表示不计入
        """
        # 取消错误不触发熔断
        if isinstance(error, DownloadCancelledError):
            return False

        # 检查错误码
        if isinstance(error, DownloaderError):
            error_code = error.error_code

            # 应该触发熔断的错误
            circuit_breaker_codes = {
                ErrorCode.RATE_LIMITED,  # API 限流
            }

            if error_code in circuit_breaker_codes:
                return True

        # 默认：不触发熔断器
        return False

    async def fetch_metadata(
        self,
        video_url: str,
        video_id: str,
    ) -> Optional[dict]:
        """
        仅获取视频元数据（不下载任何文件）。

        错误分类现状：TikHub API 的 code != 200 错误响应只带一句自由文本
        message，没有文档化/可复现的错误分类体系（不像 audios/subtitles 子对象
        那样有稳定的 errorId 取值域），无法可靠区分"视频不存在/私有/地区限制"
        与"限流/鉴权失败"等瞬时错误——贸然按字符串猜测容易把瞬时错误误判为
        内容级终态错误，导致 precheck 错误地永久拒绝一个其实可下载的视频。
        因此这里保留原行为：所有异常都吞掉返回 None，交由降级链换下一个下载器
        （如 ytdlp/youtube_data_api）判定。

        Args:
            video_url: YouTube 视频 URL
            video_id: YouTube 视频 ID

        Returns:
            视频元数据字典，失败返回 None
        """
        if not self.is_available:
            return None

        try:
            # 获取视频信息（不包含音频和字幕链接，节省配额）
            video_data = await self._fetch_video_info(
                video_id, include_audio=False, include_transcript=False
            )

            return {
                "video_id": video_id,
                "title": video_data.get("title"),
                "author": video_data.get("channel", {}).get("name"),
                "duration": video_data.get("lengthSeconds"),
                # TikHub 的元数据响应不包含直播状态字段，显式置 None 表示
                # "未知"（而非"确认不是直播"）。DownloaderManager 发现
                # live_broadcast_content 缺失/为 None 时会强制刷新一次，
                # 交给链上其他下载器（如 youtube_data_api）判定真实状态。
                "live_broadcast_content": None,
            }
        except Exception as e:
            logger.warning(f"[tikhub] Failed to get video metadata: {e}")
            return None

    async def close(self) -> None:
        """关闭 HTTP 客户端。"""
        await self.client.aclose()
