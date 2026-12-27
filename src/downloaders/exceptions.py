"""
下载器异常类定义。
"""

from dataclasses import dataclass
from typing import Optional

from src.db.models import ErrorCode


@dataclass
class DownloaderAttempt:
    """
    单次下载器尝试的结构化记录。

    用于失败归因持久化：AllDownloadersFailed 携带整条降级链每个下载器的
    尝试结果，最终由 worker 序列化为 JSON 写入 tasks.failure_details 列。
    """

    downloader: str  # 下载器名称，如 "cdp" / "ytdlp" / "tikhub"
    error_code: str  # 错误码字符串（ErrorCode.value，或熔断器等非 ErrorCode 场景的自定义标识）
    message: str  # 仅供内部诊断
    operation: Optional[str] = None
    http_status_code: Optional[int] = None


class DownloaderError(Exception):
    """下载器错误基类。"""

    def __init__(
        self,
        message: str,
        error_code: ErrorCode = ErrorCode.DOWNLOAD_FAILED,
        downloader: Optional[str] = None,
        http_status_code: Optional[int] = None,
        stop_fallback: bool = False,
        operation: Optional[str] = None,
        transcript_confirmed_absent: bool = False,
        attempts: Optional[list[DownloaderAttempt]] = None,
    ):
        self.message = message
        self.error_code = error_code
        self.downloader = downloader
        self.http_status_code = http_status_code  # HTTP 状态码（用于判断是否应该重试）
        self.stop_fallback = stop_fallback  # 是否停止降级（True 表示不再尝试其他下载器）
        self.operation = operation  # 操作类型："audio" | "transcript" | "mixed"（用于熔断分级）
        self.transcript_confirmed_absent = transcript_confirmed_absent
        self.attempts = attempts or []
        super().__init__(message)

    def as_attempt(
        self, downloader: Optional[str] = None, operation: Optional[str] = None,
    ) -> DownloaderAttempt:
        return DownloaderAttempt(
            downloader=downloader or self.downloader or "unknown",
            error_code=self.error_code.value,
            message=self.message,
            operation=self.operation or operation,
            http_status_code=self.http_status_code,
        )

    def __str__(self) -> str:
        if self.downloader:
            return f"[{self.downloader}] {self.message}"
        return self.message


class DownloaderNotAvailable(DownloaderError):
    """下载器不可用异常。"""

    def __init__(self, downloader: str, reason: str):
        super().__init__(
            message=f"{downloader} not available: {reason}",
            error_code=ErrorCode.DOWNLOAD_FAILED,
            downloader=downloader,
        )


class AllDownloadersFailed(DownloaderError):
    """所有下载器都失败异常。"""

    def __init__(
        self,
        errors: list[str],
        error_code: ErrorCode = ErrorCode.DOWNLOAD_FAILED,
        attempts: Optional[list[DownloaderAttempt]] = None,
        primary_attempt: Optional[DownloaderAttempt] = None,
    ):
        self.errors = errors
        error_msg = "\n".join(f"  · {e}" for e in errors)
        primary = primary_attempt or (attempts[-1] if attempts else None)
        super().__init__(
            message=f"All downloaders failed:\n{error_msg}",
            error_code=error_code,
            downloader=primary.downloader if primary else None,
            operation=primary.operation if primary else None,
            http_status_code=primary.http_status_code if primary else None,
            attempts=attempts,
        )
