import pytest

from src.config import Settings
from src.services.subtitle_policy import (
    SubtitleTrack, admit_subtitle, choose_subtitle, infer_script_language,
    language_family, select_ytdlp_audio, ytdlp_audio_language, ytdlp_subtitle_tracks,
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
    (None, "An English interview", [], ["en-orig"], ("en", True)),
    (None, "普通话访谈", ["en", "zh-TW"], ["zh-CN"], ("zh-TW", False)),
    (None, "普通话访谈", ["en"], [], None),
    (None, "An English interview", ["zh-CN", "en"], [], ("en", False)),
    (None, "123 !", ["zh-CN", "en"], [], None),
    (None, "123 !", ["en"], [], None),
    (None, "An English interview", ["fr"], [], None),
    (None, "How AI Works - 中文字幕", [], ["zh-CN", "en"], None),
    (None, "TED Talk (官方中字)", ["zh-CN", "en"], [], None),
    (None, "粵語訪談", [], ["yue-Hant"], ("yue-Hant", True)),
    (None, "粵語訪談", ["yue"], [], ("yue", False)),
    (None, "中文訪談", ["zh-TW", "yue"], [], None),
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


def test_translated_format_is_never_admitted_even_when_language_matches():
    info = {"subtitles": {"zh-Hans": [
        {"url": "https://example.test/?lang=en&tlang=zh-Hans", "ext": "json3"},
        {"url": "https://example.test/?lang=zh-Hans&%74lang=", "ext": "json3"},
        {"url": "https://example.test/?lang=zh-Hans", "is_translated": True, "ext": "json3"},
        {"url": "https://example.test/raw?lang=zh-Hans", "ext": "vtt"},
    ]}}
    tracks = list(ytdlp_subtitle_tracks(info))
    assert choose_subtitle(tracks[:3], audio_language="zh") is None
    selected, _ = choose_subtitle(tracks, audio_language="zh")
    assert selected.url == "https://example.test/raw?lang=zh-Hans"
    assert selected.ext == "vtt"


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
    info["formats"].append({**audio, "language": "zh-TW", "url": "https://example.test/?acont=original"})
    assert ytdlp_audio_language(info) == "zh-TW"


@pytest.mark.parametrize("protocol", ["m3u8", "m3u8_native", "http_dash_segments"])
def test_direct_original_beats_higher_preference_manifest(protocol):
    audio = {"acodec": "opus", "vcodec": "none", "url": "https://example.test/?acont=original"}
    direct = dict(audio, protocol="https", language_preference=5)
    manifest = dict(audio, protocol=protocol, language_preference=10)
    assert list(select_ytdlp_audio({"formats": [direct, manifest]})) == [direct]
