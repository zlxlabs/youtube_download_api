"""
File service module.

Handles file storage, retrieval, validation, and cleanup operations.
Files are indexed by video_id for resource sharing across tasks.
"""

import shutil
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional
from uuid import UUID, uuid4

from src.config import Settings
from src.db.database import Database
from src.db.models import FileRecord, FileType
from src.services.subtitle_policy import SubtitleProvenance
from src.utils.helpers import get_expiry_time, sanitize_filename
from src.utils.logger import logger


class AssetAlreadyExistsError(Exception):
    def __init__(self, existing: FileRecord):
        self.existing = existing
        super().__init__(f"Asset already exists: {existing.video_id}")


class FileOperationError(Exception):
    """
    Exception raised when file operations fail.

    用于标识文件操作（移动、删除等）失败的异常。
    """

    pass


class FileService:
    """
    Service for managing downloaded files.

    Files are associated with video_id (not task_id), enabling resource
    sharing across multiple tasks requesting the same video.
    """

    def __init__(self, db: Database, settings: Settings):
        """
        Initialize file service.

        Args:
            db: Database instance.
            settings: Application settings.
        """
        self.db = db
        self.settings = settings
        self.data_dir = settings.data_dir

    async def create_file_record(
        self,
        video_id: str,
        file_type: FileType,
        source_path: Path,
        quality: Optional[str] = None,
        language: Optional[str] = None,
        video_title: Optional[str] = None,
        upload_source: Optional[str] = None,
        original_format: Optional[str] = None,
        subtitle_provenance: SubtitleProvenance | None = None,
        *,
        audio_language: str | None = None,
        decision_reason: str | None = None,
    ) -> FileRecord:
        """
        Create a file record and move file to storage.

        Args:
            video_id: YouTube video ID (files are indexed by video).
            file_type: Type of file (audio/transcript).
            source_path: Path to source file.
            quality: Audio quality (e.g., "128").
            language: Transcript language (e.g., "en").
            video_title: Video title for friendly filename.

        Returns:
            Created FileRecord.
        """
        file_id = str(uuid4())
        file_format = source_path.suffix.lstrip(".")

        # Generate friendly filename: {video_id}_{sanitized_title}.{ext}
        # Fallback to video_id only if no title provided
        if video_title:
            # Calculate max bytes for title to stay under filesystem limit (255 bytes)
            # Fixed parts: {file_id}_ (37 bytes) + {video_id}_ (12 bytes) + .{ext} (~5 bytes)
            # Reserve ~55 bytes for fixed parts, ~200 bytes for title
            safe_title = sanitize_filename(video_title, max_bytes=180)
            filename = f"{video_id}_{safe_title}.{file_format}"
        else:
            filename = source_path.name

        # Determine target directory
        if file_type == FileType.AUDIO:
            target_dir = self.settings.audio_dir
        else:
            target_dir = self.settings.transcript_dir

        # Ensure directory exists
        target_dir.mkdir(parents=True, exist_ok=True)

        # Target path with UUID prefix for uniqueness
        target_filename = f"{file_id}_{filename}"
        target_path = target_dir / target_filename
        relative_path = target_path.relative_to(self.data_dir)

        # Move file to storage with error handling
        # 如果移动失败，不要创建数据库记录（避免孤立记录）
        try:
            shutil.move(str(source_path), str(target_path))
            logger.debug(f"Moved file to: {target_path}")
        except OSError as e:
            logger.error(
                f"Failed to move file from {source_path} to {target_path}: {e}"
            )
            raise FileOperationError(
                f"Failed to move file to storage: {e}"
            ) from e

        # Get file size with error handling
        try:
            file_size = target_path.stat().st_size
        except OSError as e:
            # 文件移动成功但无法获取大小，尝试清理并抛出异常
            logger.error(f"Failed to get file size for {target_path}: {e}")
            try:
                target_path.unlink()
            except OSError:
                pass
            raise FileOperationError(
                f"Failed to get file size after move: {e}"
            ) from e

        # Create record
        now = datetime.now(timezone.utc)
        file_record = FileRecord(
            id=file_id,
            video_id=video_id,
            file_type=file_type,
            filename=filename,
            filepath=str(relative_path),
            size=file_size,
            format=file_format,
            quality=quality,
            language=subtitle_provenance.language if subtitle_provenance else language,
            is_auto=subtitle_provenance.is_auto if subtitle_provenance else None,
            audio_language=subtitle_provenance.audio_language if subtitle_provenance else audio_language,
            decision_reason=subtitle_provenance.decision_reason if subtitle_provenance else decision_reason,
            upload_source=upload_source or "auto",
            original_format=original_format,
            created_at=now,
            last_accessed_at=now,
            expires_at=get_expiry_time(self.settings.file_retention_days),
        )

        # Create database record with error handling
        try:
            await self.db.create_file(file_record, supersede_unusable=True)
        except sqlite3.IntegrityError as e:
            target_path.unlink(missing_ok=True)
            if file_type != FileType.AUDIO:
                raise
            existing = await self.db.get_file_by_video(video_id, FileType.AUDIO)
            if existing is None:
                raise
            raise AssetAlreadyExistsError(existing) from e
        except Exception as e:
            # 数据库创建失败，清理已移动的文件
            logger.error(f"Failed to create file record in database: {e}")
            try:
                target_path.unlink()
                logger.info(f"Cleaned up file after database error: {target_path}")
            except OSError as cleanup_error:
                logger.warning(f"Failed to cleanup file {target_path}: {cleanup_error}")
            raise

        logger.info(f"Created file record: {file_id} ({file_type.value}) for video {video_id}")

        return file_record

    async def create_or_reuse_file_record(
        self,
        video_id: str,
        file_type: FileType,
        source_path: Path,
        quality: Optional[str] = None,
        language: Optional[str] = None,
        video_title: Optional[str] = None,
        upload_source: Optional[str] = None,
        original_format: Optional[str] = None,
        *,
        audio_language: str | None = None,
        decision_reason: str | None = None,
    ) -> tuple[FileRecord, bool]:
        try:
            return await self.create_file_record(
                video_id, file_type, source_path, quality, language, video_title,
                upload_source, original_format, audio_language=audio_language, decision_reason=decision_reason,
            ), False
        except AssetAlreadyExistsError as error:
            # A raced insert keeps the committed winner. Only a proven new file
            # refuses to adopt an unusable row that refresh failed to archive.
            if decision_reason and not self.is_reusable_file(error.existing):
                raise
            return error.existing, True

    async def get_file(self, file_id: str) -> Optional[tuple[FileRecord, Path]]:
        """
        Get file record and path by file ID.

        Also updates last access time for cleanup tracking.

        Args:
            file_id: File UUID.

        Returns:
            Tuple of (FileRecord, file Path) or None if not found or file missing.
        """
        record = await self.db.get_file(file_id)
        if not record:
            return None

        file_path = self.data_dir / record.filepath
        if not file_path.exists():
            logger.warning(f"File not found on disk: {file_path}, cleaning up record")
            await self.db.delete_file(file_id)
            return None

        # Update access time
        await self.db.update_file_access_time(file_id)

        return record, file_path

    async def get_existing_file(
        self,
        video_id: str,
        file_type: FileType,
        quality: Optional[str] = None,
        language: Optional[str] = None,
    ) -> Optional[FileRecord]:
        """
        Get existing file for a video, with physical file validation.

        This is the core method for resource reuse. It checks:
        1. Database record exists
        2. Physical file exists on disk

        If database record exists but file is missing, the record is cleaned up.

        Args:
            video_id: YouTube video ID.
            file_type: Type of file (audio/transcript).
            quality: Audio quality filter.
            language: Transcript language filter.

        Returns:
            FileRecord if valid file exists, None otherwise.
        """
        record = await self.db.get_file_by_video(
            video_id=video_id,
            file_type=file_type,
            quality=quality,
            language=language,
        )

        if not record:
            return None

        # Validate physical file exists
        file_path = self.data_dir / record.filepath
        if not file_path.exists():
            logger.warning(
                f"File record exists but file missing: {record.id} ({file_path}), "
                "cleaning up stale record"
            )
            await self.db.delete_file(record.id)
            return None

        # Update access time for valid file
        await self.db.update_file_access_time(record.id)
        logger.debug(f"Found existing {file_type.value} file for video {video_id}: {record.id}")

        return record

    def is_reusable_file(self, record: FileRecord) -> bool:
        if record.is_superseded:
            return False
        if record.upload_source == "manual":
            return True
        if record.file_type == FileType.AUDIO:
            return record.decision_reason in {"original_audio_locked", "single_audio_stream"}
        return record.decision_reason is not None and (
            self.settings.subtitle_policy != "manual_only" or record.is_auto is False
        )

    async def get_all_files_for_video(
        self, video_id: str, *, for_reuse: bool = False,
    ) -> dict[str, Optional[FileRecord]]:
        """
        Get all valid files for a video.

        Returns a dict with 'audio' and 'transcript' keys, validating
        that physical files exist.

        Args:
            video_id: YouTube video ID.

        Returns:
            Dict with 'audio' and 'transcript' FileRecords (or None if not found).
        """
        result: dict[str, Optional[FileRecord]] = {
            "audio": None,
            "transcript": None,
        }

        files = await self.db.get_files_by_video(video_id)

        for record in files:
            if record.is_superseded or (for_reuse and not self.is_reusable_file(record)):
                continue
            file_path = self.data_dir / record.filepath
            if not file_path.exists():
                logger.warning(f"Cleaning up stale file record: {record.id}")
                await self.db.delete_file(record.id)
                continue

            if result[record.file_type.value] is None:
                result[record.file_type.value] = record

        return result

    async def delete_video_resource(self, video_id: str) -> dict[str, int]:
        """Delete a video's database records, then its physical files."""
        records = await self.db.get_files_by_video(video_id)
        paths = [self.data_dir / record.filepath for record in records]
        await self.db.delete_video_resource(video_id)
        result = {"files_deleted": 0, "files_missing": 0, "files_failed": 0}
        for record, path in zip(records, paths):
            try:
                if path.is_file():
                    path.unlink()
                    result["files_deleted"] += 1
                else:
                    result["files_missing"] += 1
            except OSError as error:
                result["files_failed"] += 1
                logger.error(f"Failed to delete file {record.id} at {path}: {error}")
        return result

    async def delete_file_record(self, file_id: str) -> bool:
        """Delete one file record first, then its stored file."""
        record = await self.db.get_file(file_id)
        if record is None:
            return False
        await self.db.delete_file(file_id)
        path = self.data_dir / record.filepath
        if path.is_file():
            path.unlink()
        return True

    async def cleanup_orphan_files(
        self, grace_period_seconds: int = 600, dry_run: bool = False
    ) -> dict[str, int]:
        """Reconcile aged UUID-prefixed files not represented in the files table."""
        cutoff = datetime.now(timezone.utc).timestamp() - grace_period_seconds
        result = {"scanned": 0, "orphans_found": 0, "orphans_deleted": 0, "skipped_within_grace": 0}
        for directory in (self.settings.audio_dir, self.settings.transcript_dir):
            if not directory.exists():
                continue
            for path in directory.iterdir():
                if not path.is_file():
                    continue
                prefix = path.name.split("_", 1)[0]
                try:
                    uuid4_type = UUID(prefix)
                except ValueError:
                    continue
                if str(uuid4_type) != prefix.lower():
                    continue
                result["scanned"] += 1
                if await self.db.get_file(str(uuid4_type)):
                    continue
                if path.stat().st_mtime >= cutoff:
                    result["skipped_within_grace"] += 1
                    continue
                result["orphans_found"] += 1
                if not dry_run:
                    path.unlink()
                    result["orphans_deleted"] += 1
        return result

    async def cleanup_expired_files(self) -> int:
        """
        Clean up files that haven't been accessed within retention period.

        Returns:
            Number of files cleaned up.
        """
        cutoff_time = datetime.now(timezone.utc) - timedelta(
            days=self.settings.file_retention_days
        )

        expired_files = await self.db.get_expired_files(cutoff_time)
        deleted_count = 0

        for file_record in expired_files:
            try:
                file_path = self.data_dir / file_record.filepath

                await self.db.delete_file(file_record.id)
                if file_path.is_file():
                    file_path.unlink()
                    logger.info(f"Deleted expired file: {file_path}")
                deleted_count += 1

            except Exception as e:
                logger.error(f"Failed to delete file {file_record.id}: {e}")

        orphan_stats = await self.cleanup_orphan_files()
        if orphan_stats["orphans_deleted"]:
            logger.info(f"Deleted {orphan_stats['orphans_deleted']} orphan files")

        # Clean up empty directories
        self._cleanup_empty_dirs()

        # Clean up orphan video resources
        await self.db.delete_orphan_video_resources()

        # Clean up old completed tasks
        await self.db.delete_expired_tasks(cutoff_time)

        if deleted_count > 0:
            logger.info(f"Cleanup completed: {deleted_count} files removed")

        return deleted_count

    def _cleanup_empty_dirs(self) -> None:
        """Remove empty directories in data storage."""
        for dir_path in [self.settings.audio_dir, self.settings.transcript_dir]:
            if dir_path.exists():
                for subdir in dir_path.iterdir():
                    # next() 只检查第一个条目即返回，避免 generator 持有 fd
                    if subdir.is_dir() and next(subdir.iterdir(), None) is None:
                        try:
                            subdir.rmdir()
                            logger.debug(f"Removed empty directory: {subdir}")
                        except OSError:
                            pass

    def get_disk_usage(self) -> dict[str, int]:
        """
        Get disk usage statistics (用于 admin 面板展示).

        注意: 此方法会扫描目录计算大小，不适合在 health check 等高频路径调用。

        Returns:
            Dictionary with usage statistics.
        """
        audio_size = self._get_dir_size(self.settings.audio_dir)
        transcript_size = self._get_dir_size(self.settings.transcript_dir)
        free_space = self._get_free_space_bytes()

        return {
            "audio_size": audio_size,
            "transcript_size": transcript_size,
            "total_size": audio_size + transcript_size,
            "free_space": free_space,
        }

    def _get_dir_size(self, dir_path: Path) -> int:
        """
        Get total size of directory using os.scandir (fd-safe).

        使用 os.scandir + 递归栈替代 rglob，避免同时打开过多 fd。
        每层目录的 scandir iterator 在遍历完后自动关闭。

        Args:
            dir_path: Directory path.

        Returns:
            Total size in bytes.
        """
        if not dir_path.exists():
            return 0

        import os

        total = 0
        # 用显式栈替代递归，避免深层目录的栈溢出
        dirs_to_scan = [str(dir_path)]
        while dirs_to_scan:
            current = dirs_to_scan.pop()
            try:
                with os.scandir(current) as entries:
                    for entry in entries:
                        try:
                            if entry.is_file(follow_symlinks=False):
                                total += entry.stat(follow_symlinks=False).st_size
                            elif entry.is_dir(follow_symlinks=False):
                                dirs_to_scan.append(entry.path)
                        except OSError:
                            pass
            except (OSError, PermissionError):
                # 目录不可访问则跳过
                pass

        return total

    def _get_free_space_bytes(self) -> int:
        """
        Get free disk space in bytes using OS-level API (O(1), no directory scan).

        Returns:
            Free space in bytes, 0 if unable to determine.
        """
        import os

        try:
            stat = os.statvfs(self.data_dir)
            return stat.f_bavail * stat.f_frsize
        except (OSError, AttributeError):
            # Windows fallback
            try:
                import ctypes
                free_bytes = ctypes.c_ulonglong(0)
                # windll 仅在 Windows 上存在，mypy 按 linux 平台检查
                ctypes.windll.kernel32.GetDiskFreeSpaceExW(  # type: ignore[attr-defined]
                    ctypes.c_wchar_p(str(self.data_dir)),
                    None,
                    None,
                    ctypes.pointer(free_bytes),
                )
                return free_bytes.value
            except Exception:
                return 0

    def check_disk_space(self, required_mb: int = 100) -> bool:
        """
        Check if sufficient disk space is available.

        直接用 OS API 获取可用空间，不扫描目录。O(1) 操作。

        Args:
            required_mb: Required free space in MB.

        Returns:
            True if sufficient space available.
        """
        free_mb = self._get_free_space_bytes() / (1024 * 1024)
        return free_mb >= required_mb
