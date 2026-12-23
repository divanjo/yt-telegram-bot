from __future__ import annotations

from typing import Any

from downloader import MAX_UPLOAD_BYTES, select_video_format

MB = 1024 * 1024


def combined(format_id: str, **overrides: Any) -> dict[str, Any]:
    data: dict[str, Any] = {
        "format_id": format_id,
        "ext": "mp4",
        "vcodec": "avc1.640028",
        "acodec": "mp4a.40.2",
        "width": 1280,
        "height": 720,
        "fps": 30,
        "tbr": 2000,
        "filesize": 15 * MB,
    }
    data.update(overrides)
    return data


def video_only(format_id: str, **overrides: Any) -> dict[str, Any]:
    data: dict[str, Any] = {
        "format_id": format_id,
        "ext": "mp4",
        "vcodec": "avc1.640028",
        "acodec": "none",
        "width": 1920,
        "height": 1080,
        "fps": 30,
        "tbr": 3000,
        "filesize": 20 * MB,
    }
    data.update(overrides)
    return data


def audio_only(format_id: str, **overrides: Any) -> dict[str, Any]:
    data: dict[str, Any] = {
        "format_id": format_id,
        "ext": "m4a",
        "vcodec": "none",
        "acodec": "mp4a.40.2",
        "width": None,
        "height": None,
        "abr": 128,
        "tbr": 128,
        "filesize": 3 * MB,
    }
    data.update(overrides)
    return data


def info(*formats: dict[str, Any], duration: float = 60) -> dict[str, Any]:
    return {"formats": list(formats), "duration": duration}


def test_picks_best_merged_video_plus_audio_under_cap() -> None:
    data = info(
        video_only("137", width=1920, height=1080, filesize=20 * MB),
        audio_only("140", filesize=3 * MB),
        video_only("136", width=1280, height=720, filesize=10 * MB),
        combined("22", width=1280, height=720, filesize=15 * MB),
    )

    option = select_video_format(data, max_height=1080)

    assert option is not None
    assert option.spec == "137+140"
    assert option.merged is True
    assert option.kind == "video"
    assert (option.width, option.height) == (1920, 1080)
    assert option.estimated_size == 23 * MB


def test_combined_720_wins_when_best_merged_does_not_fit() -> None:
    data = info(
        video_only("137", width=1920, height=1080, filesize=46 * MB),
        audio_only("140", filesize=3 * MB),  # 49 МБ > 48 МБ
        combined("22", width=1280, height=720, filesize=15 * MB),
    )

    option = select_video_format(data, max_height=1080)

    assert option is not None
    assert option.spec == "22"
    assert option.merged is False


def test_prefers_h264_mp4_over_vp9_webm_at_same_resolution() -> None:
    data = info(
        video_only("248", ext="webm", vcodec="vp9", width=1920, height=1080, filesize=15 * MB),
        video_only("137", ext="mp4", vcodec="avc1.640028", width=1920, height=1080, filesize=20 * MB),
        audio_only("251", ext="webm", acodec="opus", filesize=3 * MB),
        audio_only("140", ext="m4a", acodec="mp4a.40.2", filesize=3 * MB),
    )

    option = select_video_format(data, max_height=1080)

    assert option is not None
    assert option.spec == "137+140"


def test_vertical_video_cap_uses_short_side() -> None:
    data = info(
        combined("portrait1080", width=1080, height=1920, tbr=1800, filesize=20 * MB),
        combined("portrait720", width=720, height=1280, tbr=1000, filesize=10 * MB),
        combined("landscape1080", width=1920, height=1080, tbr=1200, filesize=18 * MB),
    )

    option_1080 = select_video_format(data, max_height=1080)
    option_720 = select_video_format(data, max_height=720)

    assert option_1080 is not None and option_1080.spec == "portrait1080"
    assert option_720 is not None and option_720.spec == "portrait720"


def test_unknown_hls_quality_beats_known_lower_quality() -> None:
    hls_720 = combined(
        "hls-720",
        vcodec=None,
        acodec=None,
        width=1280,
        height=720,
        tbr=None,
        filesize=None,
        protocol="m3u8_native",
    )
    data = info(
        combined("18", width=640, height=360, filesize=8 * MB),
        hls_720,
    )

    option = select_video_format(data, max_height=1080)

    assert option is not None
    assert option.spec == "hls-720"
    assert option.estimated_size is None


def test_known_higher_quality_wins_over_unknown_lower_quality() -> None:
    hls_360 = combined(
        "hls-360",
        vcodec=None,
        acodec=None,
        width=640,
        height=360,
        tbr=None,
        filesize=None,
    )
    data = info(
        hls_360,
        combined("22", width=1280, height=720, filesize=15 * MB),
    )

    option = select_video_format(data, max_height=1080)

    assert option is not None
    assert option.spec == "22"


def test_known_oversized_format_is_not_used_as_fallback() -> None:
    data = info(
        combined("4k", width=3840, height=2160, filesize=400 * MB),
    )

    assert select_video_format(data, max_height=2160) is None


def test_audio_only_info_has_no_video_option() -> None:
    data = info(audio_only("140"), audio_only("251", ext="webm", acodec="opus"))

    assert select_video_format(data, max_height=1080) is None


def test_storyboards_and_unsafe_format_ids_are_ignored() -> None:
    data = info(
        combined("sb0", ext="mhtml", vcodec="none", acodec="none", width=160, height=90),
        combined("bad/id", width=1920, height=1080, filesize=1 * MB),
    )

    assert select_video_format(data, max_height=1080) is None


def test_default_budget_is_48_mib() -> None:
    assert MAX_UPLOAD_BYTES == 48 * 1024 * 1024


def test_has_any_video_format() -> None:
    from downloader import _has_any_video_format

    assert _has_any_video_format(info(combined("22"))) is True
    assert _has_any_video_format(info(video_only("137"))) is True
    assert _has_any_video_format(info(audio_only("140"))) is False
    assert _has_any_video_format(info(combined("drm", has_drm=True))) is False
    assert _has_any_video_format({"formats": []}) is False


def test_has_video_within_budget() -> None:
    from downloader import _has_video_within_budget

    oversized = info(combined("4k", width=3840, height=2160, filesize=400 * MB))
    assert _has_video_within_budget(oversized, 2160, MAX_UPLOAD_BYTES) is False
    assert _has_video_within_budget(oversized, 720, MAX_UPLOAD_BYTES) is False

    unknown_size = info(combined("hls", width=1280, height=720, filesize=None, tbr=None))
    assert _has_video_within_budget(unknown_size, 720, MAX_UPLOAD_BYTES) is True
    assert _has_video_within_budget(unknown_size, 360, MAX_UPLOAD_BYTES) is False

    assert _has_video_within_budget({}, 720, MAX_UPLOAD_BYTES) is False


def test_generic_video_format_respects_cap_unless_direct_link() -> None:
    from downloader import _generic_video_format

    capped = _generic_video_format(720)
    assert "best[height<=?720]" in capped
    assert not capped.endswith("/best")

    direct = _generic_video_format(720, allow_any=True)
    assert direct.endswith("/best")


def test_size_is_estimated_from_bitrate_when_filesize_missing() -> None:
    # 1500 кбит/с * 60 с / 8 = 11,25 МБ (примерно 11 250 000 байт).
    video = video_only("137", width=1920, height=1080, filesize=None, tbr=1500)
    audio = audio_only("140", filesize=None, tbr=128)
    data = info(video, audio, duration=60)

    option = select_video_format(data, max_height=1080)

    assert option is not None
    assert option.spec == "137+140"
    assert option.estimated_size == int(1500 * 1000 / 8 * 60) + int(128 * 1000 / 8 * 60)
