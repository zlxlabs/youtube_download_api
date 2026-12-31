import inspect

import pytest

from src.config import Settings

from src.services.subtitle_policy import (
    SubtitleTrack, admit_subtitle, choose_subtitle, infer_script_language,
    language_family, ytdlp_audio_language, ytdlp_subtitle_tracks,
)
from src.utils.logger import logger


@pytest.mark.parametrize(("audio", "title", "manual", "auto", "expected"), [
    ("zh-CN", "English title", [], ["en-orig"], None),
    ("cmn", "", ["zh-Hans"], ["en-orig"], ("zh-Hans", False)),
    ("zh-Hant", "", ["en"], ["zh-TW"], ("zh-TW", True)),
    ("zh-Hans", "", ["en", "zh-CN"], [], ("zh-CN", False)),
    ("en-US", "", ["zh-Hans", "en"], ["en-orig"], ("en", False)),
    ("en-US", "", ["zh-Hans"], ["en-orig"], ("en", True)),
    ("ja-JP", "", [], ["ja", "en"], ("ja", True)),
    ("fr-FR", "", [], ["en", "a.fr"], ("fr", True)),
    ("fr-FR", "", [], ["en"], None),
    ("yue-Hant", "", ["zh-Hant"], ["yue"], ("yue", True)),
    ("yue-Hant", "", ["zh-Hant"], [], None),
    (None, "普通话访谈", [], ["en-orig"], None),
    (None, "漢字の動画", [], ["en-orig"], None),
    (None, "한국어 대화", [], ["en-orig"], None),
    (None, "123 !", [], ["en-orig"], None),
    (None, "youtube_sample", [], ["en-orig"], None),
    (None, "An English interview", [], ["en-orig"], None),
    (None, "普通话访谈", ["en", "zh-TW"], ["zh-CN"], ("zh-TW", False)),
    (None, "普通话访谈", ["en"], [], None),
    (None, "An English interview", ["zh-CN", "en"], [], ("en", False)),
    (None, "123 !", ["zh-CN", "en"], [], None),
    (None, "123 !", ["en"], [], None),
    (None, "An English interview", ["fr"], [], None),
    (None, "How AI Works - 中文字幕", [], ["zh-CN", "en"], None),
    (None, "TED Talk (官方中字)", ["zh-CN", "en"], [], None),
    (None, "粵語訪談", [], ["yue-Hant"], None),
    (None, "粵語訪談", ["yue"], [], ("yue", False)),
    (None, "中文訪談", ["zh-TW", "yue"], [], None),
    (None, "中文訪談", ["zh-TW"], ["yue"], None),
    (None, "普通话访谈", [], ["zh"], None),
    (None, "TED Talk 한국어 자막", ["ko", "en"], [], None),
    (None, "How to learn ひらがな", ["ja", "en"], [], None),
    (None, "AI 中文字幕", ["zh", "en"], [], None),
    (None, "普通話訪談雙語", ["zh"], [], None),
    (None, "訪談翻譯", ["zh"], [], None),
    (None, "訪談機翻", ["zh"], [], None),
    (None, "訪談ひらがな한국어", ["ja", "ko"], [], None),
    (None, "𠮷野講座A", ["zh"], [], None),
    (None, 123, ["en"], [], None),
    (None, None, ["en"], [], None),
    ("han", "普通话访谈", ["zh", "yue", "han"], [], ("han", False)),
    ("han", "普通话访谈", ["zh", "yue"], [], None),
    ("cmn", "粵語訪談", ["yue"], [], None),
    (None, "Un café français", [], ["en-orig"], None),
    (None, "Bonjour tout le monde", [], ["en-orig"], None),
])
def test_original_only_admission(audio, title, manual, auto, expected):
    tracks = [SubtitleTrack(lang, is_auto=True) for lang in auto] + [SubtitleTrack(lang) for lang in manual]
    result = choose_subtitle(tracks, audio_language=audio, title=title)
    if expected is None:
        assert result is None
    else:
        _, provenance = result
        assert (provenance.language, provenance.is_auto) == expected
        assert provenance.audio_language == audio
        assert provenance.decision_reason == ("audio_language_match" if audio else "script_language_match")


@pytest.mark.parametrize("language", ["zh-Hans", "zh-Hant", "zh-CN", "zh-TW", "cmn-Hans"])
def test_mandarin_family(language):
    assert language_family(language) == "zh"
    assert language_family("yue-HK") == "yue"


def test_title_on_its_own_determines_script():
    assert infer_script_language("A video") is None
    assert infer_script_language("日本語の説明") == "ja"
    assert infer_script_language("42") is None


def test_english_title_is_not_overridden_by_a_localized_description():
    """Description is intentionally unread so a localized blurb cannot relabel an English title."""
    assert "description" not in inspect.signature(choose_subtitle).parameters
    assert "description" not in inspect.signature(infer_script_language).parameters
    selected = choose_subtitle(
        [SubtitleTrack("zh-CN"), SubtitleTrack("en")],
        audio_language=None,
        title="How the ocean works",
    )
    assert selected is not None and selected[1].language == "en"


def test_translated_format_is_never_admitted_even_when_language_matches():
    info = {"subtitles": {"zh-Hans": [
        {"url": "https://example.test/?lang=en&tlang=zh-Hans", "ext": "json3"},
        {"url": "https://example.test/?lang=zh-Hans&%74LaNg=", "ext": "json3"},
        {"url": "https://example.test/?lang=zh-Hans", "is_translated": True, "ext": "json3"},
        {"url": "https://example.test/raw?lang=zh-Hans", "ext": "vtt"},
    ]}}
    tracks = list(ytdlp_subtitle_tracks(info))
    assert choose_subtitle(tracks[:3], audio_language="zh") is None
    selected, _ = choose_subtitle(tracks, audio_language="zh")
    assert selected.url == "https://example.test/raw?lang=zh-Hans"
    assert selected.ext == "vtt"


def test_unknown_origin_is_not_recorded_as_automatic():
    unknown = SubtitleTrack("en", is_auto=None)
    automatic = SubtitleTrack("en", is_auto=True)
    manual = SubtitleTrack("en", is_auto=False)
    assert choose_subtitle([unknown], title="An English interview") is None
    assert choose_subtitle([automatic], title="An English interview") is None
    assert choose_subtitle([unknown], audio_language="en", policy="manual_only") is None
    selected = choose_subtitle([automatic, unknown], audio_language="en")
    assert selected is not None and selected[1].is_auto is None and selected[0] is unknown
    selected = choose_subtitle([automatic, unknown, manual], audio_language="en")
    assert selected is not None and selected[1].is_auto is False and selected[0] is manual
    selected = choose_subtitle([automatic], audio_language="en")
    assert selected is not None and selected[1].is_auto is True


def test_manual_only_settings_and_rejection_log(monkeypatch):
    monkeypatch.setenv("SUBTITLE_POLICY", "manual_only")
    settings = Settings(api_key="test", _env_file=None)
    messages = []
    sink = logger.add(lambda message: messages.append(str(message)), level="INFO")
    try:
        assert admit_subtitle([SubtitleTrack("en", is_auto=True)], audio_language="en",
                              title="", policy=settings.subtitle_policy) is None
    finally:
        logger.remove(sink)
    assert any("SUBTITLE-REJECTED" in message and "policy=manual_only" in message for message in messages)
    assert choose_subtitle([SubtitleTrack("en")], audio_language="en", policy=settings.subtitle_policy)


def test_ytdlp_audio_language_requires_independent_evidence():
    audio = {"acodec": "opus", "vcodec": "none"}
    info = {"language": "en", "automatic_captions": {"en-orig": []}, "formats": [
        {**audio, "language": "en", "language_preference": -1},
        {**audio, "url": "https://example.test/?acont=dubbed-auto", "language": "en", "language_preference": 10},
        {"acodec": "none", "language": "en", "language_preference": 10},
        {**audio, "language": "en", "audioTrack": {"isOriginal": True}},
    ]}
    assert ytdlp_audio_language(info) is None
    info["formats"].append({**audio, "language": "ja-JP", "language_preference": 0})
    assert ytdlp_audio_language(info) == "ja-JP"
    info["formats"].append({**audio, "language": "zh-TW", "url": "https://example.test/?ACONT=ORIGINAL"})
    assert ytdlp_audio_language(info) == "zh-TW"


@pytest.mark.parametrize("marker", [
    {"is_translated": True}, {"isTranslated": True}, {"is_translation": True}, {"isTranslation": True},
    {"translation_language": "en"}, {"translationLanguage": "en"}, {"kind": "translated"}, {"kind": "translation"},
])
def test_translation_metadata_excludes_track(marker):
    tracks = ytdlp_subtitle_tracks({"subtitles": {"en": [{"url": "https://example.test/raw", **marker}]}})
    assert choose_subtitle(tracks, audio_language="en") is None


@pytest.mark.parametrize("catalog", [
    {"subtitles": {"und": [{"url": "https://example.test/?lang=und", "ext": "vtt"}]}},
    {"subtitles": {"zh_CN": [{"url": "https://example.test/?lang=zh_CN", "ext": "vtt"}]}},
    {"automatic_captions": {"und": [{"url": "https://example.test/?lang=invalid"}]}},
    {"subtitles": {" ": [{"url": "https://example.test/blank"}]}},
])
def test_unclassifiable_track_key_reaches_the_catalog_and_is_refused(catalog):
    """An undecidable key must still count as a non-empty catalog that policy refused."""
    tracks = list(ytdlp_subtitle_tracks(catalog))
    key = next(iter(catalog.get("subtitles", catalog.get("automatic_captions"))))
    if not key.strip():
        assert tracks == []
    else:
        (track,) = tracks
        assert track.lang == key
        assert choose_subtitle(tracks, audio_language="en", title="An English interview") is None


def test_chat_tracks_are_not_a_caption_catalog():
    tracks = list(ytdlp_subtitle_tracks({
        "subtitles": {"live_chat": [{"url": "https://example.test/chat", "ext": "json3"}]},
        "automatic_captions": {"live_chat_replay": [{"url": "https://example.test/replay"}]},
    }))
    assert tracks == []
