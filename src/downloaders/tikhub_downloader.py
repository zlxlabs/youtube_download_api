"""
TikHub API 下载器实现。

使用 TikHub 的 YouTube API 获取视频信息和下载链接。
"""

import asyncio
import re
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Literal, Optional
from urllib.parse import parse_qs, urlparse

import httpx
from cachetools import TTLCache

from src.config import Settings
from src.core.downloader import DownloadCancelledError
from src.db.models import ErrorCode
from src.downloaders.base import BaseDownloader
from src.downloaders.exceptions import DownloaderError, DownloaderNotAvailable
from src.downloaders.models import DownloaderResult, DownloaderType, VideoMetadata
from src.services.subtitle_policy import (
    SubtitleProvenance, SubtitleTrack, admit_subtitle, audio_lock_reason, catalog_audio_rank,
    _AUDIO_METADATA_FIELDS, audio_track_identity, is_automatic_track, is_direct_audio_format,
    is_translated_track, language_family, original_audio_identities, original_audio_rank,
)
from src.services.tikhub_service import (
    CAPTIONS, TikHubError, fetch_caption_content, request_web_v2,
)
from src.utils.logger import logger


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

        # 每个 web_v2 能力独立计费，缓存亦独立；空字幕目录也是已确认的结果。
        cache_ttl_hours = settings.tikhub_cache_ttl_hours
        self._api_cache: TTLCache[tuple[str, str], dict[str, Any] | str | tuple[str, str, str | None]] = TTLCache(
            maxsize=100,
            ttl=cache_ttl_hours * 3600,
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
        *,
        audio_language: str | None = None,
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
            video_data = await self._fetch_video_data(video_id, "metadata")
            video_metadata = self._parse_video_metadata(video_data, video_id)
            video_metadata.audio_language = audio_language if language_family(audio_language) else None

            # 3. 下载音频（如果需要）
            audio_path = None
            audio_decision_reason = None
            if include_audio:
                audio_url, ext, audio_decision_reason = await self._select_audio_url(video_id)
                audio_path = await self._download_audio_chunked(audio_url, output_dir, video_id, ext)

            # 4. 下载字幕（如果需要）。探测或转换失败时保持 None（未确认），
            # 不得让 worker 将失败作为「确认无字幕」写入 SQLite。
            transcript_path = None
            provenance = None
            has_transcript = None
            transcript_rejected_by_policy = False
            transcript_error: Optional[str] = None
            transcript_error_code: Optional[str] = None
            partial_success = False
            if include_transcript:
                try:
                    directory = await self._fetch_video_data(video_id, "transcript_list")
                    selection, transcript_rejected_by_policy = self._select_subtitle(directory, video_metadata)
                    if selection is None:
                        has_transcript = False
                    else:
                        track, provenance = selection
                        transcript_path = await self._download_subtitle(
                            track.lang, output_dir, video_id
                        )
                        has_transcript = True
                except (TikHubError, httpx.HTTPError, OSError) as exc:
                    message = str(exc)
                    logger.error(
                        f"[TIKHUB_WEB_V2] Subtitle request failed for {video_id} "
                        f"(has_transcript unknown): {message}"
                    )
                    if audio_path is None:
                        raise DownloaderError(
                            message=message, error_code=ErrorCode.DOWNLOAD_FAILED,
                            downloader=self.name, operation="transcript",
                        ) from exc
                    transcript_error = message
                    transcript_error_code = ErrorCode.DOWNLOAD_FAILED.value
                    partial_success = True

            logger.info(
                f"[tikhub] Download completed: audio={audio_path}, transcript={transcript_path}"
            )

            return DownloaderResult(
                success=True,
                downloader=self.name,
                video_metadata=video_metadata,
                audio_path=audio_path,
                audio_decision_reason=audio_decision_reason,
                transcript_path=transcript_path,
                has_transcript=has_transcript,
                transcript_rejected_by_policy=transcript_rejected_by_policy,
                subtitle_provenance=provenance if transcript_path else None,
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

    async def _fetch_video_data(
        self, video_id: str, capability: Literal["metadata", "transcript_list"]
    ) -> dict[str, Any]:
        key = (video_id, capability)
        cached = self._api_cache.get(key)
        if isinstance(cached, dict):
            return cached

        params = {"video_id": video_id}
        if capability == "metadata":
            endpoint = "get_video_info_v2"
            params["need_format"] = "true"
        else:
            endpoint = CAPTIONS
        try:
            payload = await request_web_v2(self.client, self.api_key, endpoint, params)
        except httpx.HTTPStatusError as exc:
            if capability != "transcript_list" or exc.response.status_code != 429:
                raise
            # 目录限流是服务级故障，不能作为部分成功绕过熔断器。
            raise DownloaderError(
                message="API rate limit exceeded (HTTP 429)",
                error_code=ErrorCode.RATE_LIMITED,
                downloader=self.name,
                http_status_code=429,
                operation="transcript",
            ) from exc
        if not isinstance(payload, dict):
            raise TikHubError(f"{endpoint}: expected an object in data")
        if capability == "transcript_list":
            reason = self._subtitle_directory_error(payload)
            if reason is not None:
                raise TikHubError(f"Subtitle directory probe incomplete: {reason}")
        self._api_cache[key] = payload
        return payload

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
        return VideoMetadata(
            video_id=video_id,
            title=video_data.get("title"),
            author=video_data.get("author") or video_data.get("channel_name"),
            channel_id=video_data.get("channel_id"),
            duration=video_data.get("length_seconds"),
            description=video_data.get("description"),
            upload_date=video_data.get("upload_date"),
            view_count=video_data.get("view_count"),
            thumbnail=video_data.get("thumbnail_url") or self._select_thumbnail(
                video_data.get("thumbnails") or []
            ),
            source_downloader=self.name,
        )

    def _select_thumbnail(self, thumbnails: list[dict]) -> Optional[str]:
        """选择最佳缩略图 URL。"""
        if not thumbnails:
            return None

        # 选择最大分辨率的缩略图
        best = max(thumbnails, key=lambda t: t.get("width", 0) * t.get("height", 0))
        return best.get("url")

    async def _select_audio_url(self, video_id: str) -> tuple[str, str, str | None]:
        key = (video_id, "audio")
        cached = self._api_cache.get(key)
        if isinstance(cached, tuple):
            return cached

        streams = await request_web_v2(
            self.client, self.api_key, "get_video_streams_v2", {"video_id": video_id}
        )
        if not isinstance(streams, dict):
            raise TikHubError("get_video_streams_v2: expected an object in data")
        formats = (streams.get("adaptive_formats") or []) + (streams.get("formats") or [])
        audio_rows = []
        for stream in formats:
            mime = str(stream.get("mime_type") or stream.get("mimeType") or "").split(";", 1)[0].lower()
            preferred_itag = stream.get("itag") in (140, "140")
            codec = stream.get("acodec")
            if mime.startswith("video/") or not (
                mime.startswith("audio/") or preferred_itag or "audioTrack" in stream or "audio_track" in stream
                or any(stream.get(field) not in (None, "") for field in _AUDIO_METADATA_FIELDS)
                or codec not in (None, "", "none") or original_audio_rank(stream) != 0
                or audio_track_identity(stream) is not None
            ):
                continue
            audio_rows.append((stream, mime, preferred_itag))
        all_audio_streams = [stream for stream, _, _ in audio_rows]
        originals = original_audio_identities(all_audio_streams)
        candidates = []
        for stream, mime, preferred_itag in audio_rows:
            url = stream.get("url")
            if not isinstance(url, str) or not url.strip():
                continue
            if mime not in ("audio/mp4", "audio/webm") and not (not mime and preferred_itag):
                continue
            if not is_direct_audio_format(stream):
                continue
            rank = catalog_audio_rank(stream, originals)
            if rank < 0 or (originals and rank == 0):
                continue
            ext = "webm" if mime == "audio/webm" else "m4a"
            candidates.append(((rank, preferred_itag, ext == "m4a"), url, ext, stream))
        if not candidates:
            audio_lock_reason(None, all_audio_streams)
            raise TikHubError("No original audio URL available" if originals else "No audio URL available")
        _, url, ext, selected = max(candidates, key=lambda candidate: candidate[0])
        result = (url, ext, audio_lock_reason(selected, all_audio_streams))
        self._api_cache[key] = result
        return result

    @staticmethod
    def _subtitle_directory_error(video_data: dict[str, Any]) -> Optional[str]:
        """返回目录探测未完成的原因；完整的空列表也返回 None。"""
        if video_data.get("status") not in (None, "completed"):
            return f"status={video_data['status']!r}"
        captions = video_data.get("captions")
        if not isinstance(captions, list):
            return "captions missing or not a list"
        for item in captions:
            if not isinstance(item, dict):
                return "captions contains a non-object entry"
            lang = item.get("language_code")
            if not isinstance(lang, str) or not re.fullmatch(r"[a-zA-Z0-9]+(?:[.-][a-zA-Z0-9]+)*", lang):
                return "invalid caption language_code"
        return None

    def _select_subtitle(
        self, video_data: dict[str, Any], metadata: VideoMetadata,
    ) -> tuple[tuple[SubtitleTrack, SubtitleProvenance] | None, bool]:
        """Return the admitted track and whether a non-empty catalog was refused by policy."""
        tracks = []
        for entry in video_data["captions"]:
            code = entry["language_code"]
            url = entry.get("base_url") or entry.get("baseUrl") or entry.get("url") or ""
            # Three-state origin: proven automatic, proven manual, or unknown. Unknown is
            # not evidence of either, so it must not be stored as is_auto=True.
            explicit_manual = (
                entry.get("is_auto") is False or entry.get("isAuto") is False
                or entry.get("is_auto_generated") is False
                or str(entry.get("kind") or "").lower() == "manual"
            )
            if is_automatic_track(code, entry, url):
                origin: bool | None = True
            elif explicit_manual:
                origin = False
            else:
                origin = None
            tracks.append(SubtitleTrack(
                code, url, is_auto=origin, is_translated=is_translated_track(entry, url),
            ))
        selection = admit_subtitle(
            tracks, audio_language=metadata.audio_language, title=metadata.title or "",
            policy=self.settings.subtitle_policy,
        )
        return selection, selection is None and bool(tracks)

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
        self, audio_url: str, output_dir: Path, video_id: str, ext: str,
    ) -> Path:
        """
        分段下载音频文件（Range 请求）。

        通过小块 Range 请求绕过长连接下载过慢的问题。
        """
        output_path = output_dir / f"{video_id}.{ext}"
        temp_path = output_dir / f"{video_id}.{ext}.part"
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
            return await self._download_audio_simple(audio_url, output_dir, video_id, ext)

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
        self, audio_url: str, output_dir: Path, video_id: str, ext: str,
    ) -> Path:
        """
        简单下载方式（非流式，一次性读取全部内容）。

        用于调试或作为流式下载的备选方案。
        """
        output_path = output_dir / f"{video_id}.{ext}"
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
        self, language_code: str, output_dir: Path, video_id: str
    ) -> Path:
        key = (video_id, f"transcript_content:{language_code}")
        cached = self._api_cache.get(key)
        content = cached if isinstance(cached, str) else await fetch_caption_content(
            self.client, self.api_key, video_id, language_code
        )

        output_path = output_dir / f"{video_id}.{language_code}.srt"
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(content, encoding="utf-8")
        if cached is None:
            self._api_cache[key] = content
        return output_path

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

        错误不按自由文本猜测内容终态，维持返回 None 交给元数据降级链的语义。

        Args:
            video_url: YouTube 视频 URL
            video_id: YouTube 视频 ID

        Returns:
            视频元数据字典，失败返回 None
        """
        if not self.is_available:
            return None

        try:
            video_data = await self._fetch_video_data(video_id, "metadata")
            metadata = self._parse_video_metadata(video_data, video_id)
            return {
                "video_id": video_id,
                "title": metadata.title,
                "author": metadata.author,
                "duration": metadata.duration,
                # 暂不把 web_v2 的 live_status 映射为直播结论，保持 manager 的刷新语义。
                "live_broadcast_content": None,
            }
        except Exception as e:
            logger.warning(f"[tikhub] Failed to get video metadata: {e}")
            return None

    async def close(self) -> None:
        """关闭 HTTP 客户端。"""
        await self.client.aclose()
