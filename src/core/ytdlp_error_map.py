"""Classify yt-dlp errors shared by audio, subtitle and metadata extraction."""

import re

from src.db.models import ErrorCode
from src.utils.logger import logger


# First match wins. A format failure says nothing about video availability, and
# a specific playability reason (e.g. a geo-block) can follow "Video unavailable".
_ERROR_RULES = tuple(
    (re.compile(pattern, re.IGNORECASE), code, message, status)
    for pattern, code, message, status in (
        (r"\brequested format (?:is )?not available\b",
         ErrorCode.DOWNLOAD_FAILED, "{error}", None),
        (r"\bprivate video\b",
         ErrorCode.VIDEO_PRIVATE, "Video is private", None),
        (r"\b(?:not made this video available|(?:video|content) "
         r"(?:(?:is )?unavailable|is not available|is blocked)) in your country\b",
         ErrorCode.VIDEO_REGION_BLOCKED, "Video is blocked in this region", None),
        (r"\b(?:age-restricted|sign in to confirm your age)\b",
         ErrorCode.VIDEO_AGE_RESTRICTED, "Video is age-restricted, cookie required", None),
        (r"\b(?:is a livestream|live event)\b",
         ErrorCode.VIDEO_LIVE_STREAM, "Live streams are not supported", None),
        (r"\bpremieres in\b",
         ErrorCode.VIDEO_LIVE_STREAM, "Video is a scheduled premiere, not yet available", None),
        (r"\b(?:video unavailable|this video (?:is unavailable|has been removed)"
         r"|video is not available)\b",
         ErrorCode.VIDEO_UNAVAILABLE, "Video is unavailable", None),
        (r"\bhttp(?: error)? 403\b|\bforbidden\b",
         ErrorCode.RATE_LIMITED, "Rate limited by YouTube (HTTP 403)", 403),
        (r"\bhttp(?: error)? 429\b",
         ErrorCode.RATE_LIMITED, "Too many requests (HTTP 429)", 429),
        (r"\b(?:network|connection|timeout|timed out)\b",
         ErrorCode.NETWORK_ERROR, "Network error: {error}", None),
        (r"\bpo[ _]?token\b",
         ErrorCode.POT_TOKEN_FAILED, "Failed to obtain PO Token", None),
    )
)


def map_ytdlp_error(error: Exception) -> tuple[ErrorCode, str, int | None]:
    """Return the error code, message and optional HTTP status."""
    original = str(error)
    for pattern, code, message, status in _ERROR_RULES:
        if pattern.search(original):
            return code, message.format(error=original), status

    logger.warning("ytdlp_error_unclassified: {}", original[:200])
    return ErrorCode.DOWNLOAD_FAILED, original, None
