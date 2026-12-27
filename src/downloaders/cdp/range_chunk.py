"""读取并校验 CDP multipart 的字节范围和合并大小。"""

from __future__ import annotations

import re
from pathlib import Path
from typing import TYPE_CHECKING

from src.db.models import ErrorCode
from src.downloaders.exceptions import DownloaderError
from src.utils.logger import logger

if TYPE_CHECKING:
    from curl_cffi.requests import Response


_CONTENT_RANGE = re.compile(r"bytes ([0-9]+)-([0-9]+)/([0-9]+|\*)", re.IGNORECASE)


def write_range_chunk(
    response: Response, part_file: Path, start: int, end: int, total: int, downloader: str
) -> int:
    """写入前验证 206、分片起止与精确对象总长，写入时验证响应体长度。"""
    content_range = response.headers.get("Content-Range", "")
    match = _CONTENT_RANGE.fullmatch(content_range)
    if response.status_code != 206 or not match:
        raise DownloaderError(
            message=f"content_range_mismatch: HTTP {response.status_code} for bytes={start}-{end}",
            error_code=ErrorCode.CDP_DOWNLOAD_FAILED,
            downloader=downloader,
            http_status_code=response.status_code,
        )
    # 比较十进制文本，不把任意长度的响应头转成整数；未知总长 '*' 也不能证明完整。
    declared = tuple(value.lstrip("0") or "0" for value in match.groups())
    if not 0 <= start <= end < total or declared != (str(start), str(end), str(total)):
        raise DownloaderError(
            message=(
                f"content_range_mismatch: Content-Range {content_range!r} "
                f"does not match bytes {start}-{end}/{total}"
            ),
            error_code=ErrorCode.CDP_DOWNLOAD_FAILED,
            downloader=downloader,
            http_status_code=response.status_code,
        )

    expected = end - start + 1
    written = 0
    with part_file.open("wb") as output:
        for block in response.iter_content(chunk_size=8192):
            if written + len(block) > expected:
                break
            if block:
                written += output.write(block)
        else:
            if written == expected:
                return written

    raise DownloaderError(
        message=f"content_range_mismatch: body length differs from {expected} for bytes={start}-{end}",
        error_code=ErrorCode.CDP_DOWNLOAD_FAILED,
        downloader=downloader,
        http_status_code=response.status_code,
    )


def merged_size_matches(final_size: int, expected_size: int, downloader: str) -> bool:
    if final_size != expected_size:
        logger.warning(
            f"[{downloader}] Multipart size mismatch: got {final_size}, expected {expected_size}"
        )
        return False
    return True
