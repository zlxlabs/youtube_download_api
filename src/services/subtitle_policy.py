"""Original-audio evidence and transcript admission for YouTube adapters.

Contract (approved product decision):
- With an independent ``audio_language``, ``original_only`` ranks a proven manual track ahead
  of unknown origin, then automatic, in the same language family. Unknown origin stays
  ``is_auto=None`` and is never recorded as automatic. ``manual_only`` admits only proven
  manual tracks.
- Without an independent ``audio_language`` the title fallback (title only, never the
  description) admits only a track explicitly proven to be manual. Automatic tracks and
  tracks of unknown origin are never admitted on title evidence alone, and titles that mix
  scripts (CJK + Latin, kana + hangul) or carry translation words are refused outright.
- A track is "proven manual" only through an explicit non-automatic marker; absence of an
  automatic marker is not proof.
"""

import re
import unicodedata
from dataclasses import dataclass
from typing import Any, Iterable
from urllib.parse import parse_qs, urlsplit

from src.utils.logger import logger


@dataclass(frozen=True)
class SubtitleTrack:
    lang: str
    url: str = ""
    ext: str = "vtt"
    is_auto: bool | None = False
    is_translated: bool = False


@dataclass(frozen=True)
class SubtitleProvenance:
    language: str
    is_auto: bool | None
    audio_language: str | None
    decision_reason: str


def _subtitle_language(code: str) -> str:
    return re.sub(r"-orig$", "", re.sub(r"^a\.", "", code, flags=re.I), flags=re.I)


def language_family(language: object) -> str | None:
    if not isinstance(language, str) or not re.fullmatch(
        r"[a-z]{2,8}(?:-[a-z0-9]{1,8})*", language, re.I | re.ASCII
    ):
        return None
    family = language.split("-", 1)[0].lower()
    if family in {"und", "mul", "zxx"}:
        return None
    return "zh" if family == "cmn" else family


_TRANSLATION_WORDS = ("中文字幕", "中字", "双语", "熟肉", "翻译", "机翻", "字幕版", "雙語", "翻譯", "機翻")


def infer_script_language(title: object) -> str | None:
    # Localized descriptions aren't evidence of the original language.
    if not isinstance(title, str) or any(word in title for word in _TRANSLATION_WORDS):
        return None
    scripts = set()
    for char in title:
        if not char.isalpha() and char != "〇":
            continue
        name = unicodedata.name(char, "")
        if name.startswith(("CJK UNIFIED IDEOGRAPH", "CJK COMPATIBILITY IDEOGRAPH")) or char == "〇":
            scripts.add("han_script")
        elif "HIRAGANA" in name or "KATAKANA" in name:
            scripts.add("ja")
        elif name.startswith("HANGUL"):
            scripts.add("ko")
        else:
            scripts.add("other")
    if "other" not in scripts and not {"ja", "ko"} <= scripts:
        return next((script for script in ("ja", "ko", "han_script") if script in scripts), None)
    # Latin script alone cannot distinguish English from other Latin languages.
    if scripts == {"other"} and title.isascii() and not re.fullmatch(r"youtube_[\w-]+", title):
        words = re.findall(r"\b[a-z]+\b", title.lower())
        english_markers = {"and", "english", "hello", "how", "the", "this", "what", "why", "with", "your"}
        if len(words) >= 2 and english_markers.intersection(words):
            return "en"
    return None


def _query(url: str) -> dict[str, list[str]]:
    return parse_qs(urlsplit(url).query, keep_blank_values=True)


def is_translated_track(data: dict[str, Any], url: str) -> bool:
    return (
        any(key.lower() == "tlang" for key in _query(url))
        or any(data.get(key) for key in ("is_translated", "isTranslated", "is_translation", "isTranslation",
                                         "tlang", "translation_language", "translationLanguage"))
        or str(data.get("kind", "")).lower() in {"translated", "translation"}
    )


def is_automatic_track(code: str, data: dict[str, Any], url: str) -> bool:
    return (
        code.lower().startswith("a.") or code.lower().endswith("-orig")
        or any(data.get(key) for key in ("is_auto", "isAuto", "is_auto_generated"))
        or str(data.get("kind", "")).lower() == "asr"
        or any(value.lower() == "asr" for value in _query(url).get("kind", ()))
    )


def ytdlp_subtitle_tracks(info: dict[str, Any]) -> Iterable[SubtitleTrack]:
    for key in ("subtitles", "automatic_captions"):
        for lang, formats in (info.get(key) or {}).items():
            # Only chat tracks and unusable keys are dropped here. Keys with no determinable
            # family (und, mul, zh_CN) must reach the catalog so a refusal is not mistaken
            # for an empty catalog; choose_subtitle rejects them.
            if not isinstance(lang, str) or not lang.strip() or lang.lower().startswith("live_chat"):
                continue
            for fmt in sorted(formats, key=lambda f: {"json3": 0, "vtt": 1}.get(f.get("ext"), 2)):
                if url := fmt.get("url"):
                    is_auto = key == "automatic_captions" or is_automatic_track(lang, fmt, url)
                    source_lang = _query(url).get("lang", [lang])[0]
                    lang_family = language_family(_subtitle_language(lang))
                    if not is_auto or lang_family is None or language_family(source_lang) != lang_family:
                        source_lang = lang
                    yield SubtitleTrack(source_lang, url, fmt.get("ext") or "vtt", is_auto, is_translated_track(fmt, url))


def choose_subtitle(
    tracks: Iterable[SubtitleTrack], *, audio_language: str | None = None,
    title: object = None, policy: str = "original_only",
) -> tuple[SubtitleTrack, SubtitleProvenance] | None:
    """Return the admitted original-language track with its evidence, or None.

    Title fallback applies only when ``audio_language`` has no valid language family. It is
    an approved product contract that this fallback, and ``manual_only``, admit solely tracks
    whose ``is_auto is False``. Automatic and unknown-origin tracks are rejected: a title's
    script does not prove the audio language, and a missing marker is not proof of a manual
    track. With an independent audio language, ``original_only`` ranks proven manual, then
    unknown origin, then automatic, and persists unknown origin as NULL.
    """
    audio_family = language_family(audio_language)
    target = audio_family or infer_script_language(title)
    if target is None:
        return None
    families = {"zh", "yue"} if target == "han_script" else {target}
    candidates = []
    listed_families = set()
    for track in tracks:
        language = _subtitle_language(track.lang)
        family = language_family(language)
        if family not in families or track.is_translated or is_translated_track({}, track.url):
            continue
        url_languages = _query(track.url).get("lang", ())
        if any(language_family(code) != family for code in url_languages):
            continue
        listed_families.add(family)
        if track.is_auto is not False and (audio_family is None or policy == "manual_only"):
            continue
        candidates.append((track, language))
    if not candidates or len(listed_families) != 1:
        return None
    track, language = min(
        candidates,
        key=lambda entry: 0 if entry[0].is_auto is False else (1 if entry[0].is_auto is None else 2),
    )
    reason = "audio_language_match" if audio_family else "script_language_match"
    return track, SubtitleProvenance(language, track.is_auto, audio_language if audio_family else None, reason)


def admit_subtitle(
    tracks: Iterable[SubtitleTrack], *, audio_language: str | None, title: object, policy: str,
) -> tuple[SubtitleTrack, SubtitleProvenance] | None:
    selection = choose_subtitle(tracks, audio_language=audio_language, title=title, policy=policy)
    if selection is None:
        logger.info(f"SUBTITLE-REJECTED: no admissible track (policy={policy}, audio_language={audio_language})")
    return selection


def ytdlp_audio_language(info: dict[str, Any]) -> str | None:
    evidence = []
    for fmt in info.get("formats") or []:
        language = fmt.get("language")
        if not isinstance(language, str) or not language_family(language) or fmt.get("acodec") in (None, "none"):
            continue
        url = (fmt.get("url") or "").lower()
        query = _query(url)
        if ("dubbed-auto" in url or "dubbed-auto" in query.get("acont", ())
                or "dubbed-auto" in str(fmt.get("format_note") or "").lower()):
            continue
        original = "original" in query.get("acont", ())
        preference = fmt.get("language_preference")
        if original or (isinstance(preference, (int, float)) and preference >= 0):
            evidence.append(((original, preference if isinstance(preference, (int, float)) else -1), language))
    best_rank = max((rank for rank, _ in evidence), default=None)
    strongest = [language for rank, language in evidence if rank == best_rank]
    if len({language_family(language) for language in strongest}) == 1:
        return strongest[0]
    return None


ORIGINAL_AUDIO_LOCKED = "original_audio_locked"
SINGLE_AUDIO_STREAM = "single_audio_stream"
AUDIO_REUSE_REASONS = (ORIGINAL_AUDIO_LOCKED, SINGLE_AUDIO_STREAM)


def _audio_track(stream: dict[str, Any]) -> dict[str, Any]:
    for key in ("audioTrack", "audio_track"):
        track = stream.get(key)
        if isinstance(track, dict) and track:
            return track
    return {}


def _audio_tags(stream: dict[str, Any]) -> dict[str, list[str]]:
    tags: dict[str, list[str]] = {}
    url = stream.get("url")
    if isinstance(url, str):
        for key, values in _query(url).items():
            key = key.lower()
            if key == "xtags":
                for value in values:
                    for entry in value.split(":"):
                        name, sep, tag = entry.partition("=")
                        if sep:
                            tags.setdefault(name.lower(), []).append(tag.lower())
            else:
                tags.setdefault(key, []).extend(value.lower() for value in values)
    return tags


def _audio_preference(stream: dict[str, Any]) -> float:
    preference = stream.get("language_preference")
    return preference if isinstance(preference, (int, float)) else -1


def original_audio_rank(stream: dict[str, Any]) -> int:
    """Reject dubs even when the source also claims the stream is original/default."""
    track = _audio_track(stream)
    contents = _audio_tags(stream).get("acont", [])
    track_id = str(track.get("id") or "").lower()
    markers = (stream.get("format_note"), track.get("displayName"), track.get("display_name"),
               stream.get("audioTrackType"), track.get("audioTrackType"), track_id)
    if ("dubbed-auto" in str(stream.get("url") or "").lower()
            or any("dubbed" in str(marker).lower() for marker in (*contents, *markers)) or any(
                data.get(key) is True for data in (stream, track) for key in ("isDubbed", "is_dubbed")
            )):
        return -1
    if "original" in contents or re.search(r"\.4(?:\D|$)", track_id) or "original" in track_id or any(
        data.get(key) is True for data in (stream, track)
        for key in ("original", "isOriginal", "audioIsDefault")
    ):
        return 1
    return 0


AudioTrackIdentity = str | tuple[str | None, str | None]
_AUDIO_METADATA_FIELDS = (
    "audioQuality", "audio_quality", "audioChannels", "audio_channels", "audioSampleRate",
    "audio_sample_rate", "audioTrackType", "audio_track_type",
)


def _explicit_audio_track_id(stream: dict[str, Any]) -> str | None:
    """Only an explicit track id may carry original proof to another encoding of the same track."""
    track_id = str(_audio_track(stream).get("id") or "").strip().lower()
    return track_id or None


def audio_track_identity(stream: dict[str, Any]) -> AudioTrackIdentity | None:
    track = _audio_track(stream)
    label = track.get("id") or track.get("displayName") or track.get("display_name")
    if isinstance(label, str) and label.strip():
        return label.strip().lower()
    tags = _audio_tags(stream)
    languages = (stream.get("language"), track.get("language"), track.get("languageCode"),
                 track.get("language_code"), track.get("lang"), *tags.get("lang", ()))
    family = next((family for lang in languages if (family := language_family(lang))), None)
    content = next((tag for tag in tags.get("acont", ()) if tag), None)
    return (family, content) if family or content else None


def original_audio_identities(streams: Iterable[dict[str, Any]]) -> set[str | None]:
    """None records an original without an explicit track id; it never matches another stream."""
    return {_explicit_audio_track_id(stream) for stream in streams if original_audio_rank(stream) > 0}


def catalog_audio_rank(stream: dict[str, Any], originals: set[str | None]) -> int:
    rank = original_audio_rank(stream)
    if rank == 0 and originals:
        track_id = _explicit_audio_track_id(stream)
        if track_id is not None and track_id in originals:
            return 1
    return rank


def is_direct_audio_format(fmt: dict[str, Any]) -> bool:
    """False for HLS/DASH manifests, which are text playlists rather than media bytes."""
    protocol = str(fmt.get("protocol") or "").lower()
    url = str(fmt.get("url") or "").lower()
    return not any(marker in protocol for marker in ("http_dash_segments", "m3u8")) and not any(
        marker in url for marker in (".mpd", ".m3u8", "manifest")
    )


def _unlabeled_encoding_variant(stream: dict[str, Any]) -> tuple[int, bool, bool] | None:
    format_id = str(stream.get("format_id") or "").strip().lower()
    if re.fullmatch(r"\d+-\d+(?:-drc)?", format_id):
        return None
    tags = _audio_tags(stream)
    itag = stream.get("itag")
    if isinstance(itag, int) and not isinstance(itag, bool):
        number = itag
    elif isinstance(itag, str) and re.fullmatch(r"\d+", itag):
        number = int(itag)
    elif match := re.fullmatch(r"(\d+)(?:-drc)?", format_id):
        number = int(match[1])
    else:
        url_itag = next((tag for tag in tags.get("itag", ()) if re.fullmatch(r"\d+", tag)), None)
        if url_itag is None:
            return None
        number = int(url_itag)
    is_drc = format_id.endswith("-drc") or "1" in tags.get("drc", ())
    return number, is_drc, not is_direct_audio_format(stream)


def _single_audio_track(selected: dict[str, Any], rows: list[dict[str, Any]]) -> bool:
    identity = audio_track_identity(selected)
    if not rows or any(audio_track_identity(row) != identity for row in rows):
        return False
    if identity is not None:
        return True
    selected_variant = _unlabeled_encoding_variant(selected)
    if len(rows) == 1:
        row = rows[0]
        variant = _unlabeled_encoding_variant(row)
        return (selected is row or (bool(selected.get("url")) and selected["url"] == row.get("url"))
                or selected_variant is None or variant is None or selected_variant == variant)
    # Repeated encoding slots or ambiguous format IDs can hide distinct unlabeled tracks.
    variants = {_unlabeled_encoding_variant(row) for row in rows}
    return None not in variants and len(variants) == len(rows) and selected_variant in variants


def audio_lock_reason(
    selected: dict[str, Any] | None, all_audio_streams: Iterable[dict[str, Any]],
) -> str | None:
    if selected is not None:
        rows = list(all_audio_streams)
        originals = original_audio_identities(rows)
        rank = catalog_audio_rank(selected, originals)
        if rank > 0:
            return ORIGINAL_AUDIO_LOCKED
        if (rank == 0 and not originals and all(original_audio_rank(row) >= 0 for row in rows)
                and _single_audio_track(selected, rows)):
            return SINGLE_AUDIO_STREAM
    logger.info("AUDIO-LOCK-UNVERIFIED: no original-audio proof for selected stream")
    return None


def _ytdlp_audio_streams(info: dict[str, Any]) -> Iterable[dict[str, Any]]:
    return (fmt for fmt in info.get("formats") or [] if isinstance(fmt, dict)
            and fmt.get("vcodec") == "none" and fmt.get("acodec") not in (None, "none"))


def select_ytdlp_audio(
    context: dict[str, Any], *, audio_quality: int | None = None,
) -> Iterable[dict[str, Any]]:
    streams = list(_ytdlp_audio_streams(context))
    originals = original_audio_identities(streams)
    best = None
    best_key = None
    for fmt in streams:
        rank = catalog_audio_rank(fmt, originals)
        url = fmt.get("url")
        if rank < 0 or (originals and rank == 0) or not isinstance(url, str) or not url.strip():
            continue
        direct = is_direct_audio_format(fmt)
        abr = fmt.get("abr")
        budget, closeness = False, float("-inf")
        if isinstance(abr, (float, int)):
            budget = audio_quality is None or abr <= audio_quality
            closeness = abr if budget else -abr
        key = (rank, direct, _audio_preference(fmt), budget, closeness, fmt.get("ext") == "m4a")
        if best_key is None or key > best_key:
            best, best_key = fmt, key
    if best is not None:
        yield best
    else:
        audio_lock_reason(None, streams)


def ytdlp_audio_decision(
    info: dict[str, Any], *, selected: dict[str, Any] | None = None, audio_quality: int | None = None,
) -> str | None:
    streams = list(_ytdlp_audio_streams(info))
    if selected is None:
        selected = next(iter(select_ytdlp_audio(info, audio_quality=audio_quality)), None)
    elif selected is info and streams:
        # yt-dlp overlays the selected format on video-level metadata; read proof from the format itself.
        selected = next((fmt for fmt in streams if fmt.get("format_id") == info.get("format_id")
                         and fmt.get("url") == info.get("url")), None)
    return audio_lock_reason(selected, streams)
