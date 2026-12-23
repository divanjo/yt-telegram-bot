"""Интеграционный тест без интернета: локальный HTTP-сервер + ffmpeg."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

import downloader

pytestmark = pytest.mark.skipif(
    shutil.which("ffmpeg") is None, reason="нужен ffmpeg для генерации тестового видео"
)


def test_downloads_video(sample_url: str, tmp_path: Path) -> None:
    result = downloader.download_media(
        sample_url, mode="video", max_height=720, work_root=tmp_path
    )
    try:
        assert result.kind == "video"
        assert result.title == "sample"
        assert result.path.suffix == ".mp4"
        assert 0 < result.size <= downloader.MAX_UPLOAD_BYTES
        assert result.path.exists()
    finally:
        shutil.rmtree(result.path.parent, ignore_errors=True)


def test_extracts_mp3(sample_url: str, tmp_path: Path) -> None:
    result = downloader.download_media(sample_url, mode="audio", work_root=tmp_path)
    try:
        assert result.kind == "audio"
        assert result.path.suffix == ".mp3"
        assert 0 < result.size <= downloader.MAX_UPLOAD_BYTES
    finally:
        shutil.rmtree(result.path.parent, ignore_errors=True)


def test_retries_lower_and_cleans_up_when_limit_is_tiny(
    sample_url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(downloader, "MAX_UPLOAD_BYTES", 1000)
    calls: list[str] = []
    original = downloader._download_attempt

    def counting_attempt(*args: object, **kwargs: object) -> tuple[dict[str, object], Path]:
        calls.append(str(kwargs["format_spec"]))
        return original(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(downloader, "_download_attempt", counting_attempt)

    with pytest.raises(downloader.MediaDownloadError, match="не помещается"):
        downloader.download_media(sample_url, mode="video", max_height=360, work_root=tmp_path)

    # Формат с неизвестным размером пробуем один раз, а не на каждой ступени качества.
    assert calls == ["mp4"]
    assert list(tmp_path.iterdir()) == []


def test_retries_lower_and_cleans_up_for_audio_when_limit_is_tiny(
    sample_url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(downloader, "MAX_UPLOAD_BYTES", 1000)

    with pytest.raises(downloader.MediaDownloadError, match="48 кбит/с"):
        downloader.download_media(sample_url, mode="audio", work_root=tmp_path)

    assert list(tmp_path.iterdir()) == []
