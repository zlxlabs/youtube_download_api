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
