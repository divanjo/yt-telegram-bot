from __future__ import annotations

import base64
from pathlib import Path

import pytest

import bot
from downloader import DownloadResult

MB = 1024 * 1024
COOKIE_SAMPLE = (
    b"# Netscape HTTP Cookie File\n"
    b".youtube.com\tTRUE\t/\tTRUE\t0\tSID\tabc123\n"
)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("https://youtu.be/abc", "https://youtu.be/abc"),
        ("Смотри: https://www.youtube.com/watch?v=abc.", "https://www.youtube.com/watch?v=abc"),
        ("https://example.com/v?x=1&y=2), привет", "https://example.com/v?x=1&y=2"),
        ("(https://example.com/a_(b))", "https://example.com/a_(b)"),
        ("[ссылка](https://example.com/video)", "https://example.com/video"),
        ("тут нет ссылки", None),
        ("ftp://example.com/video.mp4", None),
        ("http://", None),
        ("", None),
        (None, None),
    ],
)
def test_extract_url(text: str | None, expected: str | None) -> None:
    assert bot.extract_url(text) == expected


def test_parse_allowed_ids() -> None:
    assert bot.parse_allowed_ids(None) is None
    assert bot.parse_allowed_ids("") is None
    assert bot.parse_allowed_ids("  ") is None
    assert bot.parse_allowed_ids("123") == frozenset({123})
    assert bot.parse_allowed_ids("123, 456;789 123") == frozenset({123, 456, 789})
    for bad in ("123, abc", "0", "-5", "123.45", "²"):
        with pytest.raises(ValueError):
            bot.parse_allowed_ids(bad)


def test_decode_cookies_base64() -> None:
    encoded = base64.b64encode(COOKIE_SAMPLE).decode()
    assert bot.decode_cookies_base64(encoded) == COOKIE_SAMPLE
    # Переносы строк в base64 не мешают.
    assert bot.decode_cookies_base64(encoded[:20] + "\n" + encoded[20:]) == COOKIE_SAMPLE

    with pytest.raises(ValueError, match="base64"):
        bot.decode_cookies_base64("это точно не base64!!!")
    with pytest.raises(ValueError, match="Netscape"):
        bot.decode_cookies_base64(base64.b64encode(b"just some text without tabs").decode())
    with pytest.raises(ValueError, match="пуст"):
        bot.decode_cookies_base64("   ")


def test_format_size() -> None:
    assert bot.format_size(0) == "0 Б"
    assert bot.format_size(1023) == "1023 Б"
    assert bot.format_size(1024) == "1 КБ"
    assert bot.format_size(5 * MB) == "5,0 МБ"
    assert bot.format_size(12 * MB + MB // 2) == "12,5 МБ"


def test_format_duration() -> None:
    assert bot.format_duration(None) is None
    assert bot.format_duration(0) is None
    assert bot.format_duration(59) == "0:59"
    assert bot.format_duration(60) == "1:00"
    assert bot.format_duration(3600) == "1:00:00"
    assert bot.format_duration(3661) == "1:01:01"


def _result(**overrides: object) -> DownloadResult:
    values: dict[str, object] = {
        "path": Path("video.mp4"),
        "title": "Тестовое видео",
        "kind": "video",
        "duration": 125,
        "width": 1920,
        "height": 1080,
        "size": 12 * MB,
        "max_height": 1080,
        "extractor": "Youtube",
        "webpage_url": "https://example.com/v",
    }
    values.update(overrides)
    return DownloadResult(**values)  # type: ignore[arg-type]


def test_build_caption_video() -> None:
    caption = bot.build_caption(_result())
    assert "Тестовое видео" in caption
    assert "2:05" in caption
    assert "12,0 МБ" in caption
    assert "1920×1080" in caption
    assert "Youtube" in caption


def test_build_caption_audio_has_no_dimensions() -> None:
    caption = bot.build_caption(_result(kind="audio", title="Песня", extractor=None))
    assert "Песня" in caption
    assert "1920×1080" not in caption
    assert "Youtube" not in caption


def test_build_caption_always_fits_telegram_limit() -> None:
    caption = bot.build_caption(
        _result(title="Очень длинное название " * 100, extractor="X" * 100)
    )
    assert len(caption) <= 1024
    assert "12,0 МБ" in caption


def test_parse_callback_and_keyboard() -> None:
    markup = bot.quality_keyboard("tok12345")
    callbacks = [
        button.callback_data
        for row in markup.inline_keyboard
        for button in row
        if button.callback_data
    ]
    assert len(callbacks) == 5
    for data in callbacks:
        assert len(data.encode("utf-8")) <= 64
        assert bot.parse_callback(data) is not None

    assert bot.parse_callback("dl:tok12345:best") == (
        "tok12345", "video", None, "✨ Лучшее качество"
    )
    assert bot.parse_callback("dl:tok12345:audio") == ("tok12345", "audio", None, "🎵 MP3")
    assert bot.parse_callback("dl:tok12345:video:720") == ("tok12345", "video", 720, "🎬 до 720p")

    for bad in (
        None,
        "",
        "dl:tok:best",
        "dl:tok12345:video:999",
        "dl:tok12345:video:2160",
        "dl:tok12345:unknown",
        "x:tok12345:best",
    ):
        assert bot.parse_callback(bad) is None


# ---------------------------------------------------------------------------
# Конфигурация
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        "TELEGRAM_BOT_TOKEN",
        "TELEGRAM_ALLOWED_USER_IDS",
        "YTDLP_COOKIES_BASE64",
        "YTDLP_COOKIES_FILE",
        "YTDLP_PROXY",
        "DOWNLOAD_DIR",
        "MAX_CONCURRENT_DOWNLOADS",
        "USER_COOLDOWN_SECONDS",
        "MAX_ACTIVE_JOBS_PER_USER",
        "BOT_MAX_RUNTIME_SECONDS",
    ):
        monkeypatch.delenv(name, raising=False)


def test_load_config_requires_token() -> None:
    with pytest.raises(RuntimeError, match="TELEGRAM_BOT_TOKEN"):
        bot.load_config()


def test_load_config_basic(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:token")
    monkeypatch.setenv("TELEGRAM_ALLOWED_USER_IDS", "111, 222")
    monkeypatch.setenv("DOWNLOAD_DIR", str(tmp_path))

    config = bot.load_config()
    try:
        assert config.token == "123:token"
        assert config.allowed_user_ids == frozenset({111, 222})
        assert config.max_concurrent == 2
        assert config.cooldown_seconds == 10.0
        assert config.max_jobs_per_user == 2
        assert config.max_runtime_seconds == 0
        assert config.oneshot is False
        assert config.cookies_file is None
        assert config.work_root.parent == tmp_path
        assert config.work_root.is_dir()
    finally:
        import shutil

        shutil.rmtree(config.work_root, ignore_errors=True)


def test_load_config_oneshot_ignores_runtime_timer(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:token")
    monkeypatch.setenv("DOWNLOAD_DIR", str(tmp_path))
    monkeypatch.setenv("BOT_MAX_RUNTIME_SECONDS", "19800")

    config = bot.load_config(oneshot=True)
    try:
        assert config.oneshot is True
        assert config.max_runtime_seconds == 0
    finally:
        import shutil

        shutil.rmtree(config.work_root, ignore_errors=True)


def test_load_config_decodes_cookies(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:token")
    monkeypatch.setenv("DOWNLOAD_DIR", str(tmp_path))
    monkeypatch.setenv("YTDLP_COOKIES_BASE64", base64.b64encode(COOKIE_SAMPLE).decode())
    monkeypatch.setenv("BOT_MAX_RUNTIME_SECONDS", "19800")

    config = bot.load_config()
    try:
        assert config.cookies_file is not None
        assert config.cookies_temp_path == config.cookies_file
        assert Path(config.cookies_file).read_bytes() == COOKIE_SAMPLE
        assert config.max_runtime_seconds == 19800
    finally:
        import shutil

        if config.cookies_temp_path:
            Path(config.cookies_temp_path).unlink(missing_ok=True)
        shutil.rmtree(config.work_root, ignore_errors=True)


def test_load_config_rejects_bad_limits(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:token")
    monkeypatch.setenv("DOWNLOAD_DIR", str(tmp_path))

    monkeypatch.setenv("MAX_CONCURRENT_DOWNLOADS", "0")
    with pytest.raises(RuntimeError, match="MAX_CONCURRENT_DOWNLOADS"):
        bot.load_config()

    monkeypatch.setenv("MAX_CONCURRENT_DOWNLOADS", "2")
    monkeypatch.setenv("TELEGRAM_ALLOWED_USER_IDS", "not-an-id")
    with pytest.raises(RuntimeError, match="TELEGRAM_ALLOWED_USER_IDS"):
        bot.load_config()

    monkeypatch.setenv("TELEGRAM_ALLOWED_USER_IDS", "")
    monkeypatch.setenv("YTDLP_COOKIES_BASE64", "not-base64!!!")
    with pytest.raises(RuntimeError, match="base64"):
        bot.load_config()
