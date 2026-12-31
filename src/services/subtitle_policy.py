"""Original-audio evidence and transcript admission shared by YouTube adapters.

Without independent audio-language evidence, title_conflict_guard admits an
English track only from an unambiguously English, non-mixed-script title.
Description text is intentionally unread: a localized blurb must not override
the title (a Chinese description does not make an English title Chinese).
Set SUBTITLE_POLICY=manual_only to disable automatic captions entirely.
"""

import re
from dataclasses import dataclass
from typing import Any, Iterable
from urllib.parse import parse_qs, urlsplit

from src.utils.logger import logger


@dataclass(frozen=True)
class SubtitleTrack:
    lang: str
    url: str = ""
    ext: str = "vtt"
    is_auto: bool = False
    is_translated: bool = False


@dataclass(frozen=True)
class SubtitleProvenance:
    language: str
    is_auto: bool
    audio_language: str | None
    decision_reason: str


def subtitle_language(code: str) -> str:
    return re.sub(r"-orig$", "", re.sub(r"^a\.", "", code, flags=re.I), flags=re.I)


def language_family(language: str | None) -> str | None:
    if not language or not re.fullmatch(r"[a-z]{2,8}(?:-[a-z0-9]{1,8})*", language, re.I):
        return None
    family = language.split("-", 1)[0].lower()
    if family in {"und", "mul", "zxx"}:
        return None
    return "zh" if family == "cmn" else family


def infer_script_language(title: str) -> str | None:
    """Infer a script family from the title alone.

    Description is intentionally not an input. Localized descriptions are not
    evidence of the original audio language.
    """
    if re.fullmatch(r"youtube_[\w-]+", title):
        return None
    han = re.search(r"[\u3400-\u4dbf\u4e00-\u9fff]", title)
    if han and re.search(r"[A-Za-z]{3,}", title):
        return None
    if re.search(r"[\u3041-\u30fa\uff66-\uff9f]", title):
        return "ja"
    if re.search(r"[\u1100-\u11ff\u3130-\u318f\uac00-\ud7a3]", title):
        return "ko"
    if han:
        return "han"
    # Latin script alone cannot distinguish English from other Latin languages.
    words = re.findall(r"\b[A-Za-z]+\b", title.lower())
    english_markers = {"and", "english", "hello", "how", "the", "this", "what", "why", "with", "your"}
    if title.isascii() and len(words) >= 2 and english_markers.intersection(words):
        return "en"
    return None


def is_translated_track(data: dict[str, Any], url: str) -> bool:
    query = parse_qs(urlsplit(url).query, keep_blank_values=True)
    return (
        "tlang" in query
        or any(data.get(key) for key in ("is_translated", "isTranslated", "is_translation", "isTranslation",
                                         "tlang", "translation_language", "translationLanguage"))
        or str(data.get("kind", "")).lower() in {"translated", "translation"}
    )


def ytdlp_subtitle_tracks(info: dict[str, Any]) -> Iterable[SubtitleTrack]:
    for key in ("subtitles", "automatic_captions"):
        for lang, formats in (info.get(key) or {}).items():
            for fmt in sorted(formats, key=lambda f: {"json3": 0, "vtt": 1}.get(f.get("ext"), 2)):
                if url := fmt.get("url"):
                    source_lang = parse_qs(urlsplit(url).query).get("lang", [lang])[0]
                    yield SubtitleTrack(source_lang, url, fmt.get("ext") or "vtt", key == "automatic_captions",
                                        is_translated_track(fmt, url))


def choose_subtitle(
    tracks: Iterable[SubtitleTrack], *, audio_language: str | None = None,
    title: str = "", policy: str = "original_only",
) -> tuple[SubtitleTrack, SubtitleProvenance] | None:
    """Return an admitted track and the evidence used, without I/O."""
    audio_family = language_family(audio_language)
    target = audio_family or infer_script_language(title)
    if target is None:
        return None
    families = {"zh", "yue"} if not audio_family and target == "han" else {target}
    candidates = []
    for track in tracks:
        language = subtitle_language(track.lang)
        family = language_family(language)
        if family not in families or track.is_translated or is_translated_track({}, track.url):
            continue
        candidates.append((track, language, family))
    # Han alone cannot distinguish Cantonese from Mandarin when both are listed.
    if len({entry[2] for entry in candidates}) != 1:
        return None
    track, language, _ = min(candidates, key=lambda entry: entry[0].is_auto)
    if policy == "manual_only" and track.is_auto:
        return None
    reason = "audio_language_match" if audio_family else "script_language_match"
    return track, SubtitleProvenance(language, track.is_auto, audio_language if audio_family else None, reason)


def admit_subtitle(
    tracks: Iterable[SubtitleTrack], *, audio_language: str | None, title: str,
    policy: str,
) -> tuple[SubtitleTrack, SubtitleProvenance] | None:
    selection = choose_subtitle(tracks, audio_language=audio_language, title=title, policy=policy)
    if selection is None:
        logger.info(f"SUBTITLE-REJECTED: no admissible track (policy={policy}, audio_language={audio_language})")
    return selection


def _audio_preference(stream: dict[str, Any]) -> float:
    preference = stream.get("language_preference")
    return preference if isinstance(preference, (float, int)) else -1


def original_audio_rank(stream: dict[str, Any], *, structured: bool = True) -> int:
    """Negative excludes dubs; positive ranks evidence over unmarked streams."""
    url = stream.get("url") or ""
    query = parse_qs(urlsplit(url).query)
    track = stream.get("audioTrack") or stream.get("audio_track") or {}
    name = str(track.get("displayName") or track.get("display_name") or "").lower()
    track_id = str(track.get("id") or "").lower()
    contents = query.get("acont", [])
    note = str(stream.get("format_note") or "").lower()
    if ("dubbed-auto" in url.lower() or any("dubbed" in value for value in (*contents, note, name, track_id))
            or track.get("isDubbed") or track.get("is_dubbed")):
        return -1
    if "original" in contents:
        return 3
    preference = _audio_preference(stream)
    if "(original)" in note and (structured or preference >= 0):
        return 2
    if structured and (
        "original" in name or "original" in track_id or track_id.endswith(".4")
        or track.get("isOriginal") or track.get("is_original") or track.get("audioIsOriginal")
    ):
        return 2
    return int(preference >= 0)


def ytdlp_audio_language(info: dict[str, Any]) -> str | None:
    evidence: list[tuple[tuple[int, float], str]] = []
    for fmt in info.get("formats") or []:
        language = fmt.get("language")
        if fmt.get("acodec") not in (None, "none") and isinstance(language, str) and language_family(language):
            rank = original_audio_rank(fmt, structured=False)
            if rank > 0:
                evidence.append(((rank, _audio_preference(fmt)), language))
    best_rank = max((rank for rank, _ in evidence), default=None)
    strongest = [language for rank, language in evidence if rank == best_rank]
    if len({language_family(language) for language in strongest}) == 1:
        return strongest[0]
    return None


def _audio_only_streams(formats: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        fmt for fmt in formats
        if isinstance(fmt, dict) and fmt.get("vcodec") == "none" and fmt.get("acodec") not in (None, "none")
    ]


def audio_lock_reason(
    selected: dict[str, Any] | None, streams: Iterable[dict[str, Any]],
) -> str | None:
    """Reusable lock label, or None when the choice is not proven original audio.

    ``original_audio_locked`` requires explicit evidence (``acont=original``,
    a structured original mark, or ``language_preference >= 0``).
    ``single_audio_stream`` is the only audio stream and it is not a dub.
    Unverified multi-track audio returns None and must not be reused.
    """
    rows = list(streams)
    if selected is None or original_audio_rank(selected) < 0:
        return None
    if original_audio_rank(selected) > 0:
        return "original_audio_locked"
    if len(rows) == 1:
        return "single_audio_stream"
    return None


def ytdlp_audio_decision(
    info: dict[str, Any], *, audio_quality: int | None = None,
    selected: dict[str, Any] | None = None,
) -> str | None:
    """Classify the stream yt-dlp actually selected."""
    formats = [fmt for fmt in info.get("formats") or [] if isinstance(fmt, dict)]
    streams = _audio_only_streams(formats)
    if selected is None:
        chosen = list(select_ytdlp_audio({"formats": formats}, audio_quality=audio_quality))
        selected = chosen[0] if chosen else None
    return audio_lock_reason(selected, streams)


def select_ytdlp_audio(
    context: dict[str, Any], *, audio_quality: int | None = None,
) -> Iterable[dict[str, Any]]:
    """yt-dlp format callback.

    Order is original rank, a direct URL, then language_preference. Bitrate
    breaks that tie: the highest ``abr`` still within ``audio_quality``, then
    m4a. A lower bitrate must not win only because it is later in the list.
    """
    candidates = []
    for fmt in context["formats"]:
        if fmt.get("vcodec") != "none" or fmt.get("acodec") in (None, "none"):
            continue
        rank = original_audio_rank(fmt)
        if rank < 0:
            continue
        direct = fmt.get("protocol") not in {"http_dash_segments", "m3u8", "m3u8_native"}
        abr = fmt.get("abr")
        numeric = abr if isinstance(abr, (int, float)) else None
        if numeric is None:
            budget, closeness = 0, -1.0
        elif audio_quality is None or numeric <= audio_quality:
            budget, closeness = 1, float(numeric)
        else:
            budget, closeness = 0, -float(numeric)
        # language_preference stays ahead of bitrate: it separates an original
        # track from another non-dub at the same rank. Bitrate breaks ties.
        candidates.append((
            (rank, direct, _audio_preference(fmt), budget, closeness, fmt.get("ext") == "m4a"),
            fmt,
        ))
    if candidates:
        yield max(candidates, key=lambda item: item[0])[1]
