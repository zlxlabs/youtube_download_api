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


def _decimal_gt(text: str, value: int) -> bool:
    """按十进制文本比较大小，不把任意长度的响应头转换成整数。"""
    bound = str(value)
    if len(text) != len(bound):
        return len(text) > len(bound)
    return text > bound


def _range_matches(match: re.Match[str], start: int, end: int) -> bool:
    """起止位置须与请求一致；数字型完整长度须大于结束位置（RFC 9110 14.4）。"""
    if (match[1].lstrip("0") or "0", match[2].lstrip("0") or "0") != (str(start), str(end)):
        return False
    total = match[3]
    if total == "*":
        return True
    return _decimal_gt(total.lstrip("0") or "0", end)


def write_range_chunk(
    response: Response, part_file: Path, start: int, end: int, downloader: str
) -> int:
    """只在响应范围匹配时打开分片文件，并拒绝过长或过短的响应体。"""
    content_range = response.headers.get("Content-Range", "")
    match = _CONTENT_RANGE.fullmatch(content_range)
    if response.status_code != 206 or not match:
        raise DownloaderError(
            message=f"content_range_mismatch: HTTP {response.status_code} for bytes={start}-{end}",
            error_code=ErrorCode.CDP_DOWNLOAD_FAILED,
            downloader=downloader,
            http_status_code=response.status_code,
        )
    if not _range_matches(match, start, end):
        raise DownloaderError(
            message=(
                f"content_range_mismatch: Content-Range {content_range!r} "
                f"does not cover bytes={start}-{end}"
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
