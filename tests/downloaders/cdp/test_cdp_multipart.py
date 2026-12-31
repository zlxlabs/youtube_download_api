"""
CDP 分片多线程下载测试脚本。

专门测试 curl_cffi 分片下载功能（优化后的动态分片 + 并发控制版本）。

测试前准备：
1. 启动 Chrome with CDP：
   Windows:
   "C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe" --remote-debugging-port=9222 --user-data-dir=C:\\temp\\chrome-cdp

   Mac:
   /Applications/Google\\ Chrome.app/Contents/MacOS/Google\\ Chrome --remote-debugging-port=9222 --user-data-dir=/tmp/chrome-cdp

2. 设置 CDP_URLS 环境变量（真实 CDP 端点，无默认值）：
   Linux/Mac: export CDP_URLS=http://127.0.0.1:9222
   Windows:   set CDP_URLS=http://127.0.0.1:9222
   未设置时不构造任何地址：pytest 下 skip，直接运行时打印 [SKIP] 并以 0 退出。

3. 运行测试：
   uv run python tests/downloaders/cdp/test_cdp_multipart.py
"""

import asyncio
import os
import sys
import time
from collections import Counter, defaultdict
from pathlib import Path
from unittest.mock import MagicMock, Mock

import pytest


@pytest.fixture(autouse=True)
def no_ffmpeg_probe(monkeypatch):
    from src.services.transcode_service import TranscodeService
    monkeypatch.setattr(TranscodeService, "_check_ffmpeg", lambda self: True)

from curl_cffi import requests as curl_requests

# 添加项目根目录到 sys.path
project_root = Path(__file__).parent.parent.parent.parent
sys.path.insert(0, str(project_root))

from src.config import Settings, get_settings
from src.db.models import ErrorCode
from src.downloaders.cdp import CDPDownloader
from src.downloaders.cdp.audio_downloader import AudioDownloader
from src.downloaders.exceptions import DownloaderError
from src.utils.logger import logger


_SOURCE = bytes(range(200))


@pytest.fixture
def multipart(tmp_path, monkeypatch):
    """固定分片以核对实际 HTTP Range；仅移除时钟等待，不替换线程。"""
    downloader = AudioDownloader(MagicMock(cdp_multipart_chunks=1))
    monkeypatch.setattr(downloader, "_calculate_dynamic_chunks", lambda _: [(0, 0, 99), (1, 100, 199)])
    sleep = asyncio.sleep

    async def yield_without_delay(_):
        await sleep(0)

    monkeypatch.setattr(asyncio, "sleep", yield_without_delay)
    target = tmp_path / "audio.webm"

    def download():
        return asyncio.run(downloader._download_with_curl_cffi_multipart(
            "https://example.test/audio", target, len(_SOURCE), {}
        ))

    return target, download


@pytest.fixture
def http(monkeypatch):
    def install(respond):
        calls = Counter()
        responses = defaultdict(list)

        def get(url, *, headers, stream, **kwargs):
            assert url == "https://example.test/audio" and stream is True
            request_range = headers["Range"]
            calls[request_range] += 1
            start, end = {"bytes=0-99": (0, 99), "bytes=100-199": (100, 199)}[request_range]
            status, headers, body = respond(start, end)
            response = Mock(status_code=status, headers=curl_requests.Headers(headers))
            response.iter_content.return_value = iter((body[:20], b"", body[20:]))
            responses[request_range].append(response)
            return response

        monkeypatch.setattr(curl_requests, "get", get)
        return calls, responses

    return install


def _partial(start, end):
    return 206, {"content-range": f"bytes {start}-{end}/{len(_SOURCE)}"}, _SOURCE[start:end + 1]


@pytest.mark.parametrize(
    "defect",
    [
        "ignored",
        "wrong-status",
        "wrong-start",
        "wrong-end",
        "missing",
        "malformed",
        "total-equals-end",
        "total-less-than-end",
        "total-unknown",
        "total-shorter-than-object",
        "total-longer-than-object",
    ],
)
def test_multipart_rejects_unmatched_range_before_writing(multipart, http, monkeypatch, defect):
    target, download = multipart

    def respond(start, end):
        status, headers, body = _partial(start, end)
        if defect == "ignored":
            return 200, {}, _SOURCE
        if defect == "wrong-status":
            return 200, headers, body
        bad_header = {
            "wrong-start": {"Content-Range": f"bytes {start + 1}-{end}/200"},
            "wrong-end": {"Content-Range": f"bytes {start}-{end - 1}/200"},
            "missing": {},
            "malformed": {"Content-Range": f"bytes {start}-{end}/not-a-size"},
            # RFC 9110 14.4：数字型完整长度 <= 末字节位置时 Content-Range 无效。
            "total-equals-end": {"Content-Range": f"bytes {start}-{end}/{end}"},
            "total-less-than-end": {"Content-Range": f"bytes {start}-{end}/{end - 49}"},
            "total-unknown": {"Content-Range": f"bytes {start}-{end}/*"},
            "total-shorter-than-object": {"Content-Range": f"bytes {start}-{end}/199"},
            "total-longer-than-object": {"Content-Range": f"bytes {start}-{end}/201"},
        }[defect]
        return status, bad_header, body

    opened = Mock(wraps=Path.open)
    monkeypatch.setattr(Path, "open", lambda path, *args, **kwargs: opened(path, *args, **kwargs))
    calls, responses = http(respond)

    with pytest.raises(DownloaderError, match="content_range_mismatch") as exc_info:
        download()

    assert exc_info.value.error_code == ErrorCode.CDP_DOWNLOAD_FAILED
    assert calls["bytes=0-99"] == 3  # 持续不合规用尽既有尝试次数
    opened.assert_not_called()
    for response in responses["bytes=0-99"]:
        response.iter_content.assert_not_called()
        response.close.assert_called_once_with()
    assert not target.exists()
    assert list(target.parent.iterdir()) == []


@pytest.mark.parametrize("extra", [-1, 1], ids=["short", "long"])
def test_multipart_rejects_wrong_body_size(multipart, http, extra):
    target, download = multipart

    def respond(start, end):
        status, headers, body = _partial(start, end)
        if start != 0:
            # 若另一任务在取消前启动，不让其线程留下分片（取消窗口不在本卡范围内）。
            return 200, {}, _SOURCE
        return status, headers, body[:-1] if extra < 0 else body + b"!"

    calls, responses = http(respond)
    with pytest.raises(DownloaderError, match="content_range_mismatch: body length") as exc_info:
        download()

    assert exc_info.value.error_code == ErrorCode.CDP_DOWNLOAD_FAILED
    assert calls["bytes=0-99"] == 3
    for response in responses["bytes=0-99"]:
        response.iter_content.assert_called_once_with(chunk_size=8192)
        response.close.assert_called_once_with()
    assert not target.exists()
    assert list(target.parent.iterdir()) == []


def test_multipart_merges_matching_ranges_byte_for_byte(multipart, http):
    target, download = multipart
    calls, _ = http(_partial)

    assert download() is True
    assert calls == {"bytes=0-99": 1, "bytes=100-199": 1}
    assert target.read_bytes() == _SOURCE
    assert list(target.parent.iterdir()) == [target]


@pytest.mark.parametrize(
    "content_range",
    [
        pytest.param(lambda start, end: f"bytes {start}-{end}/{len(_SOURCE)}", id="exact-total"),
        pytest.param(lambda start, end: f"bytes {start:03d}-{end:03d}/{len(_SOURCE):04d}", id="leading-zeros"),
    ],
)
def test_multipart_accepts_valid_content_range_total(multipart, http, content_range):
    """只有精确总长（允许前导零）才能通过并逐字节合并。"""
    target, download = multipart
    calls, _ = http(
        lambda start, end: (
            206,
            {"Content-Range": content_range(start, end)},
            _SOURCE[start:end + 1],
        )
    )

    assert download() is True
    assert calls == {"bytes=0-99": 1, "bytes=100-199": 1}
    assert target.read_bytes() == _SOURCE
    assert list(target.parent.iterdir()) == [target]


@pytest.mark.asyncio
@pytest.mark.parametrize("length", ["approx-only", "exact", "stale-exact", "inconsistent-parts"])
async def test_audio_download_checks_full_object_length(tmp_path, monkeypatch, length):
    settings = Settings(
        _env_file=None, api_key="test-key", cdp_use_curl_cffi=True,
        cdp_enable_multipart=True, cdp_multipart_min_size=1 << 20,
    )
    downloader = AudioDownloader(settings)
    cutoff = settings.cdp_multipart_min_size
    source = bytes(range(256)) * (cutoff // 256 + 1)
    filesize = {"approx-only": None, "stale-exact": cutoff}.get(length, len(source))
    info = {"url": "https://example.test/audio", "filesize_approx": cutoff, "ext": "webm"}
    if filesize is not None:
        info["filesize"] = filesize
    monkeypatch.setattr(downloader, "_ytdlp_extract_info", lambda *_: info)
    monkeypatch.setattr(downloader, "_calculate_dynamic_chunks", lambda size: [
        (0, 0, size // 2 - 1), (1, size // 2, size - 1),
    ])
    calls = Counter()

    def get(url, *, headers, **kwargs):
        assert url == info["url"] and kwargs["stream"] is True
        requested = headers.get("Range")
        calls[requested] += 1
        if requested:
            start, end = map(int, requested.removeprefix("bytes=").split("-"))
            total = len(source) + (length == "inconsistent-parts" and start > 0)
            response = Mock(status_code=206, headers={"Content-Range": f"bytes {start}-{end}/{total}"})
            response.iter_content.return_value = iter([source[start:end + 1]])
        else:
            response = Mock(status_code=200)
            response.iter_content.return_value = iter([source])
        return response

    monkeypatch.setattr(curl_requests, "get", get)
    extracted = await downloader.extract_video_info(
        "https://example.test/video", "test", tmp_path / "unused.cookies.txt", "task",
        include_transcript=False,
    )
    target, reason = await downloader.download_audio(extracted.audio_info, "test", "task", tmp_path, {})

    assert reason is None
    assert target.read_bytes() == source
    assert extracted.audio_info.filesize == filesize
    assert list(tmp_path.iterdir()) == [target]
    if length == "approx-only":
        assert calls == {None: 1}
    elif length == "stale-exact":
        assert calls[None] == 1
        assert calls[f"bytes=0-{cutoff // 2 - 1}"] > 0
    elif length == "inconsistent-parts":
        assert calls[None] == 1
        assert calls[f"bytes={len(source) // 2}-{len(source) - 1}"] > 0
    else:
        assert calls == {
            f"bytes=0-{len(source) // 2 - 1}": 1,
            f"bytes={len(source) // 2}-{len(source) - 1}": 1,
        }


@pytest.mark.parametrize("size", [97, 103], ids=["short-within-old-tolerance", "long"])
def test_multipart_discards_wrong_merged_size(multipart, http, monkeypatch, size):
    target, download = multipart
    calls, _ = http(_partial)
    real_open = Path.open
    warning = Mock(wraps=logger.warning)
    monkeypatch.setattr(logger, "warning", warning)

    def open_for_merge(path, mode, *args, **kwargs):
        if mode == "rb" and path.suffix == ".part0":
            # 模拟已通过响应校验的分片在合并前发生磁盘内容变化。
            path.write_bytes(_SOURCE[:size])
        return real_open(path, mode, *args, **kwargs)

    monkeypatch.setattr(Path, "open", open_for_merge)

    assert download() is False
    assert calls == {"bytes=0-99": 1, "bytes=100-199": 1}
    warning.assert_any_call(f"[cdp] Multipart size mismatch: got {size + 100}, expected 200")
    assert not target.exists()
    assert list(target.parent.iterdir()) == []


@pytest.mark.requires_external
@pytest.mark.asyncio
async def test_cdp_multipart_download():
    assert await _run_cdp_multipart_download() is True


async def _run_cdp_multipart_download():
    """测试 CDP 分片下载器（优化版：动态分片 + 并发控制）。"""
    # 测试视频 URL
    test_url = os.getenv(
        "TEST_VIDEO_URL",
        "https://www.youtube.com/watch?v=jUO6Mcp9KYw"
    )
    video_id = test_url.split("v=")[-1].split("&")[0]

    logger.info("=" * 60)
    logger.info("CDP Multipart Download Test (Optimized Version)")
    logger.info("=" * 60)
    logger.info(f"Test URL: {test_url}")
    logger.info(f"Video ID: {video_id}")

    # 加载配置
    settings = get_settings()

    # 临时修改配置（强制启用分片下载）
    settings.cdp_enabled = True
    settings.cdp_use_curl_cffi = True
    settings.cdp_enable_multipart = True  # 启用分片下载
    settings.cdp_multipart_chunks = 6  # 最大并发数
    settings.cdp_multipart_min_size = 1 * 1024 * 1024  # 降低阈值到 1MB

    # CDP 端点只从环境变量取（无默认地址）；未配置时跳过，不构造任何地址
    cdp_url = os.environ.get("CDP_URLS")
    if not cdp_url:
        message = "CDP_URLS 未设置：该测试需要真实 CDP 端点"
        if "PYTEST_CURRENT_TEST" in os.environ:
            pytest.skip(message)
        logger.info(f"[SKIP] {message}")
        return None
    settings.cdp_urls = cdp_url

    logger.info("-" * 60)
    logger.info("Configuration:")
    logger.info(f"  CDP URLs: {settings.cdp_url_list}")
    logger.info(f"  Multipart Enabled: {settings.cdp_enable_multipart}")
    logger.info(f"  Max Concurrent: {settings.cdp_multipart_chunks}")
    logger.info(f"  Min Size Threshold: {settings.cdp_multipart_min_size / 1024 / 1024:.1f}MB")
    logger.info(f"  Chunk Size Range: 2-8MB (dynamic)")
    logger.info("-" * 60)

    # 创建输出目录
    output_dir = project_root / "data" / "tmp" / "test_cdp_multipart"
    output_dir.mkdir(parents=True, exist_ok=True)

    # 清理旧文件
    for f in output_dir.glob("*"):
        if f.is_file():
            f.unlink()

    logger.info(f"Output dir: {output_dir}")

    # 创建下载器
    downloader = CDPDownloader(settings)

    # 检查是否可用
    if not downloader.is_available:
        logger.error("CDP downloader is not available!")
        logger.error("Please check:")
        logger.error("1. Chrome is running with CDP enabled")
        logger.error("2. CDP_ENABLED=true")
        logger.error("3. Playwright is installed: pip install playwright")
        logger.error("4. curl_cffi is installed: pip install curl-cffi")
        return False

    logger.info("CDP downloader is available")

    # 执行下载
    start_time = time.time()
    try:
        logger.info("")
        logger.info("Starting multipart download test...")
        logger.info("(Watch for progress logs with chunk completion status)")
        logger.info("-" * 60)

        result = await downloader.download_resources(
            video_url=test_url,
            video_id=video_id,
            output_dir=output_dir,
            include_audio=True,
            include_transcript=False,
        )

        elapsed = time.time() - start_time

        logger.info("")
        logger.info("=" * 60)
        logger.info("Download Result:")
        logger.info("=" * 60)
        logger.info(f"Success: {result.success}")
        logger.info(f"Downloader: {result.downloader}")
        logger.info(f"Title: {result.video_metadata.title if result.video_metadata else 'N/A'}")
        logger.info(f"Audio Path: {result.audio_path}")
        logger.info(f"Elapsed Time: {elapsed:.2f}s")

        if result.audio_path and result.audio_path.exists():
            size_mb = result.audio_path.stat().st_size / 1024 / 1024
            speed_mbps = size_mb / elapsed
            logger.info(f"Audio Size: {size_mb:.2f} MB")
            logger.info(f"Download Speed: {speed_mbps:.2f} MB/s")
            logger.info("=" * 60)
            logger.info("[PASSED] Multipart download test completed successfully!")
            logger.info("=" * 60)
            return True
        else:
            logger.error("[FAILED] Audio file not found!")
            return False

    except Exception as e:
        elapsed = time.time() - start_time
        logger.error("=" * 60)
        logger.error(f"Download failed after {elapsed:.2f}s: {e}")
        logger.error("=" * 60)
        import traceback
        traceback.print_exc()
        return False


def main():
    """主函数。"""
    try:
        success = asyncio.run(_run_cdp_multipart_download())
    except KeyboardInterrupt:
        logger.info("Test interrupted by user")
        sys.exit(130)
    except Exception as e:
        logger.error(f"Test failed: {e}", exc_info=True)
        sys.exit(1)
    if success is None:
        # CDP_URLS 未配置，已打印 [SKIP]
        sys.exit(0)
    sys.exit(0 if success else 1)


if __name__ == "__main__":
    main()
