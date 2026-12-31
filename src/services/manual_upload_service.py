"""
人工上传服务模块。

处理人工上传音频文件的完整流程：验证、转码、存储、元数据管理。
"""

import tempfile
import uuid
from pathlib import Path
from typing import Optional

from fastapi import UploadFile

from src.config import Settings
from src.db.database import Database
from src.db.models import FileType, VideoInfo
from src.downloaders.manager import DownloaderManager
from src.services.file_service import AssetAlreadyExistsError, FileService
from src.services.transcode_service import TranscodeError, TranscodeService
from src.utils.helpers import extract_video_id
from src.utils.logger import logger


class ManualUploadError(Exception):
    """人工上传错误基类。"""

    pass


class AudioAlreadyExistsError(ManualUploadError):
    """音频文件已存在错误。"""

    def __init__(self, video_id: str, existing_source: str):
        self.video_id = video_id
        self.existing_source = existing_source
        super().__init__(f"Audio file already exists for video {video_id}")


class InvalidFileFormatError(ManualUploadError):
    """文件格式无效错误。"""

    pass


class FileTooLargeError(ManualUploadError):
    """文件过大错误。"""

    pass


class ManualUploadService:
    """
    人工上传服务。

    协调文件上传、转码、元数据解析和存储的完整流程。
    """

    def __init__(
        self,
        db: Database,
        file_service: FileService,
        transcode_service: TranscodeService,
        downloader_manager: DownloaderManager,
        settings: Settings,
    ) -> None:
        self.db = db
        self.file_service = file_service
        self.transcode_service = transcode_service
        self.downloader_manager = downloader_manager
        self.settings = settings

    def _get_allowed_formats(self) -> set[str]:
        formats: set[str] = set()
        for ext in (
            self.settings.manual_upload_allowed_video_formats.split(",")
            + self.settings.manual_upload_allowed_audio_formats.split(",")
        ):
            ext = ext.strip().lower()
            if not ext:
                continue
            if not ext.startswith("."):
                ext = f".{ext}"
            formats.add(ext)
        return formats

    async def handle_upload(
        self,
        video_url: str,
        uploaded_file: UploadFile,
        manual_metadata: Optional[dict] = None,
    ) -> dict:
        if not self.settings.manual_upload_enabled:
            raise ManualUploadError("Manual upload is disabled")

        video_id = extract_video_id(video_url)
        if not video_id:
            raise ManualUploadError("Invalid YouTube URL")

        logger.info(f"[ManualUpload] Starting upload for video {video_id}")

        max_size = self.settings.manual_upload_max_size_mb * 1024 * 1024
        if uploaded_file.size and uploaded_file.size > max_size:
            raise FileTooLargeError(
                f"File too large: {uploaded_file.size / 1024 / 1024:.2f}MB "
                f"(max: {self.settings.manual_upload_max_size_mb}MB)"
            )

        existing_audio = await self.file_service.get_existing_file(
            video_id=video_id,
            file_type=FileType.AUDIO,
        )

        if existing_audio is not None and self.file_service.is_reusable_file(existing_audio):
            logger.warning(f"[ManualUpload] Audio already exists for {video_id}")
            raise AudioAlreadyExistsError(video_id, existing_audio.upload_source)

        existing_transcript = await self.file_service.get_existing_file(
            video_id=video_id,
            file_type=FileType.TRANSCRIPT,
        )

        if existing_transcript:
            logger.info(
                f"[ManualUpload] Transcript already exists for {video_id}, "
                "will add audio to complement it"
            )

        video_resource = await self.db.get_video_resource(video_id)
        if video_resource is None or video_resource.video_info is None:
            fetched = VideoInfo.from_dict(await self.downloader_manager.get_metadata(video_url, video_id))
            if fetched is not None and any(value is not None for value in fetched.to_dict().values()):
                # Trusted metadata remains useful even after a failed upload. Don't
                # overwrite newer data published while the network request was in flight.
                async with self.db.transaction():
                    video_resource = await self.db.get_or_create_video_resource(video_id)
                    if video_resource.video_info is None:
                        await self.db.update_video_resource(video_id, video_info=fetched)

        supplied = {
            field: value for field, value in (manual_metadata or {}).items()
            if field in Database.MANUAL_METADATA_FIELDS and value is not None
            and (field in ("duration", "view_count") or value)
        }

        temp_dir = Path(tempfile.mkdtemp(prefix="manual_upload_"))
        try:
            original_filename = uploaded_file.filename or "uploaded_file.tmp"
            file_extension = Path(original_filename).suffix or ".tmp"
            temp_filename = f"{uuid.uuid4().hex}{file_extension}"
            original_path = temp_dir / temp_filename
            original_format = file_extension.lstrip(".")

            logger.info(
                f"[ManualUpload] Saving uploaded file: {original_filename} "
                f"(temp: {temp_filename})"
            )

            content = await uploaded_file.read()

            if not content:
                raise ManualUploadError("Uploaded file is empty")

            with open(original_path, "wb") as f:
                f.write(content)

            if not original_path.exists():
                raise ManualUploadError(f"Failed to save file to {original_path}")

            saved_size = original_path.stat().st_size
            if saved_size != len(content):
                raise ManualUploadError(
                    f"File size mismatch: uploaded {len(content)} bytes, "
                    f"saved {saved_size} bytes"
                )

            logger.debug(
                f"[ManualUpload] File saved successfully: {saved_size / 1024 / 1024:.2f} MB"
            )

            allowed_formats = self._get_allowed_formats()
            if original_path.suffix.lower() not in allowed_formats:
                raise InvalidFileFormatError(
                    f"Unsupported file format: {original_format}. "
                    f"Supported: {', '.join(sorted(allowed_formats))}"
                )

            if not self.transcode_service.is_supported_format(original_path):
                raise InvalidFileFormatError(
                    f"Unsupported file format: {original_format}. "
                    f"Supported: {', '.join(sorted(allowed_formats))}"
                )

            logger.info(f"[ManualUpload] Transcoding {original_format} to m4a")
            try:
                m4a_path = await self.transcode_service.transcode_to_m4a(
                    input_file=original_path,
                    output_dir=temp_dir,
                    target_bitrate=self.settings.audio_quality,
                )
            except TranscodeError as e:
                raise ManualUploadError(str(e)) from e

            try:
                async with self.db.transaction():
                    video_resource = await self.db.get_or_create_video_resource(video_id)
                    auto_metadata = video_resource.video_info
                    auto_fields = auto_metadata.to_dict() if auto_metadata else {}
                    merged_metadata = VideoInfo(**(auto_fields | supplied))
                    if auto_metadata is not None or supplied:
                        await self.db.update_video_resource(
                            video_id, video_info=merged_metadata, manual_fields=supplied,
                        )
                    # Publish field provenance together with the manual-audio record.
                    file_record = await self.file_service.create_file_record(
                        video_id=video_id,
                        file_type=FileType.AUDIO,
                        source_path=m4a_path,
                        quality=str(self.settings.audio_quality),
                        video_title=merged_metadata.title,
                        upload_source="manual",
                        original_format=original_format,
                    )
            except AssetAlreadyExistsError as error:
                raise AudioAlreadyExistsError(video_id, error.existing.upload_source) from error

            logger.info(f"[ManualUpload] Upload completed successfully: {file_record.id}")

            return {
                "video_id": video_id,
                "video_info": merged_metadata,
                "audio_file": file_record,
                "transcript_file": existing_transcript,
                "original_format": original_format,
                "metadata_source": "auto" if auto_metadata else "manual",
            }

        finally:
            import shutil

            try:
                shutil.rmtree(temp_dir)
                logger.debug(f"[ManualUpload] Cleaned up temp directory: {temp_dir}")
            except Exception as e:
                logger.warning(f"[ManualUpload] Failed to cleanup temp dir: {e}")

    async def get_video_status(self, video_id: str) -> dict:
        """
        获取视频资源状态，包括元数据信息。

        如果数据库中没有元数据，会主动从 YouTube 获取并缓存。

        Args:
            video_id: YouTube 视频 ID

        Returns:
            包含资源状态和视频元数据的字典
        """
        files = await self.file_service.get_all_files_for_video(video_id)
        audio_file = files.get("audio")
        transcript_file = files.get("transcript")

        # 获取 video_info（如果存在）
        video_resource = await self.db.get_video_resource(video_id)
        video_info_dict = None

        if video_resource and video_resource.video_info:
            # 数据库有缓存，直接使用
            video_info_dict = video_resource.video_info.to_dict()
            logger.debug(f"[VideoStatus] Using cached metadata for {video_id}")
        else:
            # 数据库没有元数据，主动获取
            logger.info(f"[VideoStatus] No cached metadata for {video_id}, fetching from API")
            try:
                video_url = f"https://www.youtube.com/watch?v={video_id}"
                metadata = await self.downloader_manager.get_metadata(video_url, video_id)

                if metadata:
                    # 成功获取元数据，保存到数据库
                    video_info_dict = metadata
                    logger.info(
                        f"[VideoStatus] Fetched metadata for {video_id}: "
                        f"{metadata.get('title', 'N/A')[:50]}"
                    )
                else:
                    logger.warning(f"[VideoStatus] Failed to fetch metadata for {video_id}")
            except Exception as e:
                # 获取元数据失败不影响主流程
                logger.warning(f"[VideoStatus] Error fetching metadata for {video_id}: {e}")

        return {
            "video_id": video_id,
            "has_audio": audio_file is not None,
            "has_transcript": transcript_file is not None,
            "audio_source": audio_file.upload_source if audio_file else None,
            "transcript_source": transcript_file.upload_source if transcript_file else None,
            "audio_created_at": audio_file.created_at if audio_file else None,
            "transcript_created_at": transcript_file.created_at if transcript_file else None,
            "can_upload_audio": audio_file is None or not self.file_service.is_reusable_file(audio_file),
            "video_info": video_info_dict,
        }

    async def list_manual_uploads(
        self,
        limit: int = 20,
        offset: int = 0,
    ) -> dict:
        cursor = await self.db.execute(
            """
            SELECT f.*, vr.video_info
            FROM files f
            LEFT JOIN video_resources vr ON f.video_id = vr.video_id
            WHERE f.file_type = 'audio' AND f.upload_source = 'manual'
            ORDER BY f.created_at DESC
            LIMIT ? OFFSET ?
            """,
            (limit, offset),
        )
        rows = await cursor.fetchall()

        count_cursor = await self.db.execute(
            """
            SELECT COUNT(*)
            FROM files
            WHERE file_type = 'audio' AND upload_source = 'manual'
            """
        )
        count_row = await count_cursor.fetchone()
        total = count_row[0] if count_row else 0

        uploads = []
        for row in rows:
            import json

            video_info = None
            if row["video_info"]:
                video_info_dict = json.loads(row["video_info"])
                video_info = VideoInfo.from_dict(video_info_dict)

            uploads.append(
                {
                    "video_id": row["video_id"],
                    "file_id": row["id"],
                    "title": video_info.title if video_info else None,
                    "author": video_info.author if video_info else None,
                    "size": row["size"],
                    "format": row["format"],
                    "original_format": row["original_format"],
                    "created_at": row["created_at"],
                }
            )

        return {
            "uploads": uploads,
            "total": total,
            "limit": limit,
            "offset": offset,
        }

    async def delete_manual_upload(self, video_id: str) -> bool:
        cursor = await self.db.execute(
            """
            SELECT id FROM files
            WHERE video_id = ? AND file_type = 'audio' AND upload_source = 'manual'
            """,
            (video_id,),
        )
        row = await cursor.fetchone()

        if not row:
            return False

        file_id = row["id"]
        deleted = await self.file_service.delete_file_record(file_id)
        if not deleted:
            return False
        logger.info(f"[ManualUpload] Deleted manual upload for video {video_id}")
        return True
