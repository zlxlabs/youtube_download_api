"""
TikHub API service for fetching YouTube subtitles.

Uses TikHub's YouTube Web V2 API to fetch subtitles by video and language.
"""

import asyncio
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional
from urllib.parse import parse_qs, urlparse

import httpx

from src.config import Settings


TIKHUB_WEB_V2 = "https://api.tikhub.io/api/v1/youtube/web_v2"
CAPTIONS = "get_video_captions"
CAPTION_POLL_LIMIT = 10
CAPTION_POLL_INTERVAL = 2

# Subtitle language priority: Chinese > English > Others
SUBTITLE_PRIORITY = [
    "zh-Hans",  # Simplified Chinese
    "zh-Hant",  # Traditional Chinese
    "zh",       # Chinese (generic)
    "en",       # English
]

# Non-transcript subtitle "languages" exposed by yt-dlp
NON_TRANSCRIPT_LANGS = {
    "live_chat",
    "live_chat_replay",
}


@dataclass
class SubtitleInfo:
    """Subtitle URL information extracted from yt-dlp."""

    lang: str
    url: str
    is_auto: bool = False


class TikHubError(Exception):
    """TikHub response does not satisfy the web_v2 contract."""


async def request_web_v2(
    client: httpx.AsyncClient, api_key: str | None, endpoint: str, params: dict[str, str]
) -> Any:
    if not api_key:
        raise TikHubError("TikHub API key not configured")
    response = await client.get(
        f"{TIKHUB_WEB_V2}/{endpoint}", params=params,
        headers={"accept": "application/json", "Authorization": f"Bearer {api_key}"},
    )
    response.raise_for_status()
    try:
        envelope = response.json()
    except ValueError as exc:
        raise TikHubError(f"{endpoint}: invalid JSON") from exc
    if not isinstance(envelope, dict) or envelope.get("code") != 200 or "data" not in envelope:
        raise TikHubError(f"{endpoint}: unsuccessful TikHub response")
    return envelope["data"]


async def fetch_caption_content(
    client: httpx.AsyncClient, api_key: str | None, video_id: str, language_code: str
) -> str:
    payload = await request_web_v2(client, api_key, CAPTIONS, {
        "video_id": video_id, "language_code": language_code, "format": "srt",
    })
    if isinstance(payload, dict) and payload.get("status") == "processing":
        job_id = payload.get("job_id")
        if not isinstance(job_id, str) or not job_id.strip():
            raise TikHubError("Caption job is processing without a job_id")
        for _ in range(CAPTION_POLL_LIMIT):
            await asyncio.sleep(CAPTION_POLL_INTERVAL)
            payload = await request_web_v2(client, api_key, "get_video_captions_result", {
                "job_id": job_id, "format": "srt",
            })
            status = payload.get("status") if isinstance(payload, dict) else None
            if status == "completed":
                break
            if status not in ("queued", "active"):
                raise TikHubError(f"Unexpected caption job status: {status!r}")
        else:
            raise TikHubError(f"Caption job exceeded {CAPTION_POLL_LIMIT} polls")

    # web_v2 同步成功返回 data 为对象（video_id/language_code/format/content），
    # 异步 completed 同样是对象，历史响应则是裸 SRT 字符串，两者都要吃下。
    data = payload
    content = data.get("content") if isinstance(data, dict) else data
    if not isinstance(content, str) or not content.strip():
        shape = (
            f"{type(data).__name__} keys={sorted(data)}"
            if isinstance(data, dict)
            else type(data).__name__
        )
        raise TikHubError(f"Missing SRT caption content (data={shape})")
    return content


class TikHubService:
    """
    TikHub API service for fetching YouTube subtitles.

    This service uses TikHub's API to fetch subtitles instead of directly
    accessing YouTube, which helps avoid 429 rate limiting errors.
    """

    def __init__(self, settings: Settings):
        """
        Initialize TikHub service.

        Args:
            settings: Application settings containing TikHub API key.
        """
        self.settings = settings
        self.api_key = settings.tikhub_api_key

    @property
    def is_available(self) -> bool:
        """Check if TikHub service is configured and available."""
        return bool(self.api_key)

    def extract_subtitle_urls(self, info: dict[str, Any]) -> list[SubtitleInfo]:
        """
        Extract subtitle URLs from yt-dlp video info.

        Args:
            info: yt-dlp extracted video information.

        Returns:
            List of SubtitleInfo objects sorted by language priority.
        """
        subtitles: list[SubtitleInfo] = []

        # Extract manual subtitles
        if info.get("subtitles"):
            for lang, formats in info["subtitles"].items():
                if not self._is_valid_subtitle_lang(lang):
                    continue
                url = self._find_best_subtitle_url(formats)
                if url:
                    subtitles.append(SubtitleInfo(lang=lang, url=url, is_auto=False))

        # yt-dlp also exposes machine-translated tracks and synthetic `-orig` keys.
        # Use the original track's actual language, not a translation target/key.
        for formats in info.get("automatic_captions", {}).values():
            url = self._find_best_subtitle_url(formats)
            if not url:
                continue
            query = parse_qs(urlparse(url).query)
            lang = query.get("lang", [""])[0]
            if self._is_valid_subtitle_lang(lang) and "tlang" not in query:
                code = f"a.{lang}"
                if not any(s.lang in (lang, code) for s in subtitles):
                    subtitles.append(SubtitleInfo(lang=code, url=url, is_auto=True))

        # Sort by priority
        def priority_key(s: SubtitleInfo) -> tuple[int, int]:
            try:
                lang_priority = SUBTITLE_PRIORITY.index(s.lang.removeprefix("a."))
            except ValueError:
                lang_priority = len(SUBTITLE_PRIORITY)
            # Prefer manual over auto
            auto_priority = 1 if s.is_auto else 0
            return (lang_priority, auto_priority)

        subtitles.sort(key=priority_key)
        return subtitles

    def _is_valid_subtitle_lang(self, lang: str) -> bool:
        """
        Determine whether a subtitle language represents a real transcript.

        Filters out non-transcript streams like live chat replays.
        """
        if not lang:
            return False
        normalized = lang.strip().lower()
        if normalized in NON_TRANSCRIPT_LANGS:
            return False
        if normalized.startswith("live_chat"):
            return False
        return True

    def _find_best_subtitle_url(self, formats: list[dict[str, Any]]) -> Optional[str]:
        """
        Find the best subtitle URL from available formats.

        Prefers json3 format when extracting the original track language from its URL.

        Args:
            formats: List of subtitle format dictionaries.

        Returns:
            Best subtitle URL or None.
        """
        if not formats:
            return None

        # Prefer json3 format when identifying the original track.
        for fmt in formats:
            if fmt.get("ext") == "json3":
                url = fmt.get("url")
                if url:
                    return str(url)

        # Fallback to first available
        for fmt in formats:
            url = fmt.get("url")
            if url:
                return str(url)

        return None

    async def fetch_subtitle(
        self, video_id: str, language_code: str, output_path: Path
    ) -> None:
        """Fetch SRT for a known video and language, without probing the directory."""
        async with httpx.AsyncClient(timeout=60.0) as client:
            content = await fetch_caption_content(client, self.api_key, video_id, language_code)
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(content, encoding="utf-8")
