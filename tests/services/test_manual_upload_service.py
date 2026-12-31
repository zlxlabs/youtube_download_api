import asyncio
import io
import shutil
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import UploadFile

from src.config import Settings
from src.db.database import Database
from src.db.models import FileType, VideoInfo
from src.services.file_service import FileService
from src.services.files_view import build_files_response
from src.services.manual_upload_service import AudioAlreadyExistsError, ManualUploadError, ManualUploadService
from src.services.transcode_service import TranscodeError, TranscodeService


class DummyTranscodeService:
    SUPPORTED_VIDEO_FORMATS = {".mp4"}
    SUPPORTED_AUDIO_FORMATS = {".m4a"}

    def is_supported_format(self, file_path: Path) -> bool:
        return True

    async def transcode_to_m4a(self, input_file: Path, output_dir: Path, target_bitrate: int = 128):
        output_path = output_dir / f"{input_file.stem}.m4a"
        shutil.copy(input_file, output_path)
        return output_path


class FailingTranscodeService(DummyTranscodeService):
    async def transcode_to_m4a(self, input_file: Path, output_dir: Path, target_bitrate: int = 128):
        raise TranscodeError("Transcode failed")


@pytest.mark.asyncio
async def test_manual_upload_success(tmp_path: Path):
    settings = Settings(
        api_key="test",
        wecom_webhook_url="",
        data_dir=tmp_path,
        manual_upload_enabled=True,
        manual_upload_allowed_video_formats=".mp4",
        manual_upload_allowed_audio_formats=".m4a",
    )
    settings.ensure_directories()

    db = Database(settings.db_path)
    await db.connect()

    file_service = FileService(db, settings)
    transcode_service = DummyTranscodeService()

    # Mock DownloaderManager, get_metadata 返回测试元数据
    downloader_manager = MagicMock()
    downloader_manager.get_metadata = AsyncMock(return_value={
        "title": "Test Title",
        "author": "Test Author",
        "duration": 123,
    })

    service = ManualUploadService(
        db=db,
        file_service=file_service,
        transcode_service=transcode_service,
        downloader_manager=downloader_manager,
        settings=settings,
    )

    content = b"fake-data"
    upload = UploadFile(filename="test.mp4", file=io.BytesIO(content))
    upload.size = len(content)

    result = await service.handle_upload(
        video_url="https://www.youtube.com/watch?v=dQw4w9WgXcQ",
        uploaded_file=upload,
        manual_metadata=None,
    )

    file_record = result["audio_file"]
    assert file_record.upload_source == "manual"
    assert file_record.original_format == "mp4"

    list_result = await service.list_manual_uploads(limit=10, offset=0)
    assert list_result["total"] == 1
    assert list_result["uploads"][0]["video_id"] == "dQw4w9WgXcQ"

    await db.disconnect()


@pytest.mark.asyncio
async def test_manual_upload_m4a_end_to_end(tmp_path: Path):
    """
    线上事故回归（2026-07-25）：上传 .m4a 时临时文件与转码输出撞名，
    ffmpeg 拒绝执行并删掉输入文件，接口返回 422。

    这里用真实 TranscodeService（只 stub 掉 ffmpeg 调用），走完整上传链路。
    """
    settings = Settings(
        api_key="test",
        wecom_webhook_url="",
        data_dir=tmp_path,
        manual_upload_enabled=True,
        manual_upload_allowed_video_formats=".mp4",
        manual_upload_allowed_audio_formats=".m4a",
    )
    settings.ensure_directories()

    db = Database(settings.db_path)
    await db.connect()

    file_service = FileService(db, settings)

    with patch.object(TranscodeService, "_check_ffmpeg", return_value=True):
        transcode_service = TranscodeService()

    async def fake_ffmpeg(cmd, timeout, log_fallback):
        # 复刻真实 ffmpeg：输入输出同路径时拒绝执行，并把该文件删掉
        input_file = Path(cmd[cmd.index("-i") + 1])
        output_file = Path(cmd[-1])
        if input_file == output_file:
            output_file.unlink(missing_ok=True)
            return 254, b"", b"Output same as Input #0 - exiting"
        output_file.write_bytes(b"transcoded audio")
        return 0, b"", b""

    downloader_manager = MagicMock()
    downloader_manager.get_metadata = AsyncMock(return_value={
        "title": "Test Title",
        "author": "Test Author",
        "duration": 123,
    })

    service = ManualUploadService(
        db=db,
        file_service=file_service,
        transcode_service=transcode_service,
        downloader_manager=downloader_manager,
        settings=settings,
    )

    content = b"fake-aac-data"
    upload = UploadFile(filename="某个很长的中文标题.m4a", file=io.BytesIO(content))
    upload.size = len(content)

    with patch.object(transcode_service, "validate_file", AsyncMock(return_value=True)), \
            patch.object(transcode_service, "_get_audio_codec", AsyncMock(return_value="aac")), \
            patch.object(transcode_service, "_run_command", side_effect=fake_ffmpeg):
        result = await service.handle_upload(
            video_url="https://www.youtube.com/watch?v=dQw4w9WgXcQ",
            uploaded_file=upload,
            manual_metadata=None,
        )

    file_record = result["audio_file"]
    assert file_record.upload_source == "manual"
    assert file_record.original_format == "m4a"
    assert (settings.data_dir / file_record.filepath).exists()

    await db.disconnect()


@pytest.mark.asyncio
async def test_manual_upload_metadata_cached_on_failure(tmp_path: Path):
    settings = Settings(
        api_key="test",
        wecom_webhook_url="",
        data_dir=tmp_path,
        manual_upload_enabled=True,
        manual_upload_allowed_video_formats=".mp4",
        manual_upload_allowed_audio_formats=".m4a",
    )
    settings.ensure_directories()

    db = Database(settings.db_path)
    await db.connect()

    file_service = FileService(db, settings)
    transcode_service = FailingTranscodeService()

    # Mock DownloaderManager, get_metadata 返回测试元数据
    downloader_manager = MagicMock()
    downloader_manager.get_metadata = AsyncMock(return_value={
        "title": "Test Title",
        "author": "Test Author",
        "duration": 123,
    })

    service = ManualUploadService(
        db=db,
        file_service=file_service,
        transcode_service=transcode_service,
        downloader_manager=downloader_manager,
        settings=settings,
    )

    content = b"fake-data"
    upload = UploadFile(filename="test.mp4", file=io.BytesIO(content))
    upload.size = len(content)

    try:
        with pytest.raises(ManualUploadError, match="Transcode failed"):
            await service.handle_upload(
                video_url="https://www.youtube.com/watch?v=dQw4w9WgXcQ",
                uploaded_file=upload,
                manual_metadata=None,
            )

        video_resource = await db.get_video_resource("dQw4w9WgXcQ")
        assert video_resource is not None
        assert video_resource.video_info is not None
        assert video_resource.video_info.title == "Test Title"
        assert video_resource.video_info.author == "Test Author"
        assert video_resource.video_info.duration == 123
    finally:
        await db.disconnect()


@pytest.mark.asyncio
@pytest.mark.parametrize("source_kind, reason", [
    ("auto", None),
    ("auto", "original_audio_locked"),
    ("auto", "single_audio_stream"),
    ("manual", None),
])
async def test_manual_upload_quality_audio_returns_409(tmp_path: Path, source_kind, reason):
    settings = Settings(api_key="test", wecom_webhook_url="", data_dir=tmp_path,
        manual_upload_enabled=True, manual_upload_allowed_video_formats=".mp4",
        manual_upload_allowed_audio_formats=".m4a")
    settings.ensure_directories()
    db = Database(settings.db_path)
    await db.connect()
    files = FileService(db, settings)
    source = tmp_path / "prior.m4a"
    source.write_bytes(b"prior")
    original = await files.create_file_record(
        "video000123", FileType.AUDIO, source, quality="128", upload_source=source_kind,
        audio_decision_reason=reason,
    )
    manager = MagicMock(get_metadata=AsyncMock(return_value={}))
    service = ManualUploadService(db, files, DummyTranscodeService(), manager, settings)
    replace = source_kind == "auto" and reason is None
    url = "https://www.youtube.com/watch?v=video000123"
    try:
        status = await service.get_video_status(original.video_id)
        assert status["has_audio"] is True
        assert status["can_upload_audio"] is replace
        upload = UploadFile(filename="next.mp4", file=io.BytesIO(b"new"), size=3)
        if not replace:
            with pytest.raises(AudioAlreadyExistsError):
                await service.handle_upload(url, upload)
        else:
            result = await service.handle_upload(url, upload)
            manual = await db.get_file_by_video(original.video_id, FileType.AUDIO)
            assert manual.id == result["audio_file"].id != original.id
            assert manual.upload_source == "manual" and files.is_reusable_file(manual)
            assert (settings.data_dir / manual.filepath).read_bytes() == b"new"
            assert (await service.get_video_status(original.video_id))["can_upload_audio"] is False
            with pytest.raises(AudioAlreadyExistsError):
                await service.handle_upload(url, UploadFile(filename="again.mp4", file=io.BytesIO(b"new"), size=3))
        archived, path = await files.get_file(original.id)
        assert (archived.id, archived.quality, archived.filepath) == (original.id, "128", original.filepath)
        assert archived.is_superseded is replace
        assert path.read_bytes() == b"prior"
        def file_url(record):
            return f"/api/v1/files/{record.id}"
        for record in ([archived, manual] if replace else [archived]):
            response = build_files_response(record, None, audio_url=file_url, transcript_url=file_url).model_dump()
            assert response["audio"]["url"] == file_url(record)
            assert response["audio"]["bitrate"] == 128
        rows = [row for row in await db.get_files_by_video(original.video_id) if row.file_type == FileType.AUDIO]
        assert len(rows) == (2 if replace else 1)
    finally:
        await db.disconnect()


@pytest.mark.asyncio
async def test_concurrent_manual_uploads_arbitrate_in_sqlite(tmp_path: Path):
    settings = Settings(api_key="test", wecom_webhook_url="", data_dir=tmp_path,
        manual_upload_enabled=True, manual_upload_allowed_video_formats=".mp4",
        manual_upload_allowed_audio_formats=".m4a")
    settings.ensure_directories()
    db = Database(settings.db_path)
    await db.connect()
    files = FileService(db, settings)
    await db.execute("INSERT INTO video_resources (video_id) VALUES ('video000123')")
    manager = MagicMock()
    manager.get_metadata = AsyncMock(return_value={})
    service = ManualUploadService(db, files, DummyTranscodeService(), manager, settings)
    original_lookup = files.get_existing_file
    arrivals = 0
    gate = asyncio.Event()

    async def concurrent_lookup(video_id, file_type, quality=None, language=None):
        nonlocal arrivals
        if file_type == FileType.AUDIO:
            arrivals += 1
            if arrivals == 2:
                gate.set()
            await gate.wait()
        return await original_lookup(video_id, file_type, quality, language)

    files.get_existing_file = concurrent_lookup
    uploads = [UploadFile(filename=f"{i}.mp4", file=io.BytesIO(b"same")) for i in range(2)]
    for upload in uploads:
        upload.size = 4
    results = await asyncio.gather(*(
        service.handle_upload("https://www.youtube.com/watch?v=video000123", upload)
        for upload in uploads
    ), return_exceptions=True)
    assert sum(isinstance(result, AudioAlreadyExistsError) for result in results) == 1
    rows = [row for row in await db.get_files_by_video("video000123") if row.file_type == FileType.AUDIO]
    assert len(rows) == 1
    assert len(list(settings.audio_dir.iterdir())) == 1
    await db.disconnect()
