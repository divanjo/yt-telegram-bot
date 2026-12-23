"""Скачивание видео и аудио через yt-dlp.

Модуль не зависит от Telegram, поэтому его можно тестировать отдельно.
"""

from __future__ import annotations

import logging
import re
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

import yt_dlp
from yt_dlp.utils import YoutubeDLError

logger = logging.getLogger(__name__)

# Telegram Bot API разрешает ботам загружать файлы до 50 МБ.
# Оставляем небольшой запас, чтобы отправка гарантированно прошла.
MAX_UPLOAD_BYTES = 48 * 1024 * 1024

DEFAULT_VIDEO_CAPS = (2160, 1440, 1080, 720, 480, 360, 240, 144)
AUDIO_BITRATES = (192, 128, 96, 64, 48)

_SAFE_FORMAT_ID = re.compile(r"^[A-Za-z0-9_.\-]+$")
_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")
_IMAGE_EXTS = {"mhtml", "jpg", "jpeg", "png", "webp", "gif"}
_VIDEO_EXTS = {"mp4", "webm", "mkv", "mov", "flv", "avi", "3gp", "ts", "m4v"}
_AUDIO_ONLY_EXTS = {"m4a", "mp3", "ogg", "oga", "opus", "flac", "wav", "aac", "wma"}

# Сортировка форматов в yt-dlp: сначала разрешение, потом H.264 и MP4/AAC
# (их лучше всего проигрывает Telegram), затем fps и битрейт.
_FORMAT_SORT = ["res", "vcodec:h264", "fps", "acodec:aac", "ext:mp4:m4a", "br"]


class MediaDownloadError(Exception):
    """Ошибка с текстом, который можно показать пользователю Telegram."""


@dataclass(frozen=True)
class DownloadResult:
    path: Path
    title: str
    kind: Literal["video", "audio"]
    duration: int | None
    width: int | None
    height: int | None
    size: int
    max_height: int | None
    extractor: str | None
    webpage_url: str


@dataclass(frozen=True)
class _Option:
    spec: str
    kind: Literal["video"]
    width: int | None
    height: int | None
    estimated_size: int | None
    quality: tuple[Any, ...]
    merged: bool


class _YtDlpLogger:
    """Переводит сообщения yt-dlp в обычный logging."""

    def debug(self, message: str) -> None:
        logger.debug("%s", message)

    def warning(self, message: str) -> None:
        logger.debug("yt-dlp warning: %s", message)

    def error(self, message: str) -> None:
        logger.debug("yt-dlp error: %s", message)


def _as_float(value: Any) -> float | None:
    try:
        if value is None:
            return None
        return float(value)
    except (TypeError, ValueError):
        return None


def _as_int(value: Any) -> int | None:
    number = _as_float(value)
    return int(number) if number is not None else None


def _site(url: str) -> str:
    """Короткое имя сайта для логов (без путей и query-параметров)."""
    try:
        return urlsplit(url).hostname or "unknown"
    except ValueError:
        return "unknown"


def _resolution(fmt: dict[str, Any]) -> int:
    """«Короткая» сторона кадра: 1080 для 1920x1080 и для 1080x1920."""
    width = _as_int(fmt.get("width"))
    height = _as_int(fmt.get("height"))
    if width and height:
        return min(width, height)
    return height or width or 0


def _classify_format(fmt: dict[str, Any]) -> Literal["combined", "video_only", "audio"] | None:
    """Определяет, что содержит формат: видео+аудио, только видео или только аудио."""
    ext = str(fmt.get("ext") or "").lower()
    if ext in _IMAGE_EXTS:
        return None

    raw_vcodec = fmt.get("vcodec")
    raw_acodec = fmt.get("acodec")
    vcodec_none = raw_vcodec is not None and str(raw_vcodec).lower() == "none"
    acodec_none = raw_acodec is not None and str(raw_acodec).lower() == "none"

    if vcodec_none and acodec_none:
        return None

    has_video = (
        (raw_vcodec is not None and not vcodec_none)
        or fmt.get("width") is not None
        or fmt.get("height") is not None
        or fmt.get("vbr") is not None
        or (ext in _VIDEO_EXTS and ext not in _AUDIO_ONLY_EXTS and raw_vcodec != "none")
    )
    has_audio = (
        (raw_acodec is not None and not acodec_none)
        or fmt.get("abr") is not None
        or ext in _AUDIO_ONLY_EXTS
    )

    if vcodec_none or not has_video:
        return "audio" if has_audio and not acodec_none else None
    if acodec_none:
        return "video_only"
    # Если кодеки неизвестны (например, HLS), считаем формат готовым видео
    # со звуком — так безопаснее, чем потерять звук.
    return "combined"


def _estimate_size(fmt: dict[str, Any], duration: float | None) -> int | None:
    """Размер файла в байтах: точный, приблизительный или оценка по битрейту."""
    for key in ("filesize", "filesize_approx"):
        size = _as_int(fmt.get(key))
        if size and size > 0:
            return size
    tbr = _as_float(fmt.get("tbr")) or _as_float(fmt.get("vbr")) or _as_float(fmt.get("abr"))
    if tbr and duration and duration > 0:
        return int(tbr * 1000 / 8 * duration)
    return None


def _is_h264(fmt: dict[str, Any]) -> int:
    vcodec = str(fmt.get("vcodec") or "").lower()
    return int(vcodec.startswith("avc") or "h264" in vcodec)


def _is_aac(fmt: dict[str, Any]) -> int:
    acodec = str(fmt.get("acodec") or "").lower()
    return int(acodec.startswith(("mp4a", "aac")))


def _video_quality(fmt: dict[str, Any]) -> tuple[Any, ...]:
    return (
        _resolution(fmt),
        _is_h264(fmt),
        int(str(fmt.get("ext") or "").lower() == "mp4"),
        _as_float(fmt.get("fps")) or 0.0,
        _as_float(fmt.get("tbr")) or _as_float(fmt.get("vbr")) or 0.0,
    )


def _audio_quality(fmt: dict[str, Any]) -> tuple[Any, ...]:
    ext = str(fmt.get("ext") or "").lower()
    return (
        _is_aac(fmt),
        _as_float(fmt.get("abr")) or _as_float(fmt.get("tbr")) or 0.0,
        int(ext in ("m4a", "mp4")),
        int(ext == "mp3"),
    )


def _merged_option(video: dict[str, Any], audio: dict[str, Any], size: int | None) -> _Option:
    return _Option(
        spec=f"{video['format_id']}+{audio['format_id']}",
        kind="video",
        width=_as_int(video.get("width")),
        height=_as_int(video.get("height")),
        estimated_size=size,
        quality=_video_quality(video) + _audio_quality(audio),
        merged=True,
    )


def _combined_option(fmt: dict[str, Any], size: int | None) -> _Option:
    return _Option(
        spec=str(fmt["format_id"]),
        kind="video",
        width=_as_int(fmt.get("width")),
        height=_as_int(fmt.get("height")),
        estimated_size=size,
        quality=_video_quality(fmt) + _audio_quality(fmt),
        merged=False,
    )


def select_video_format(
    info: dict[str, Any],
    max_height: int | None = None,
    max_bytes: int = MAX_UPLOAD_BYTES,
) -> _Option | None:
    """Выбирает формат yt-dlp для видео.

    Сначала ищем вариант, который гарантированно помещается в ``max_bytes``.
    Если же среди форматов с неизвестным размером есть более качественный,
    пробуем его: после скачивания размер всё равно проверяется, и при
    превышении лимита загрузка повторится в меньшем качестве.
    """
    duration = _as_float(info.get("duration"))
    combined: list[tuple[dict[str, Any], int, int | None]] = []
    video_only: list[tuple[dict[str, Any], int, int | None]] = []
    audio_only: list[tuple[dict[str, Any], int, int | None]] = []

    for fmt in info.get("formats") or []:
        if not isinstance(fmt, dict) or fmt.get("has_drm"):
            continue
        format_id = str(fmt.get("format_id") or "")
        if not _SAFE_FORMAT_ID.fullmatch(format_id):
            continue
        kind = _classify_format(fmt)
        if kind is None:
            continue
        res = _resolution(fmt)
        if kind != "audio" and max_height is not None and res > max_height:
            continue
        item = (fmt, res, _estimate_size(fmt, duration))
        if kind == "combined":
            combined.append(item)
        elif kind == "video_only":
            video_only.append(item)
        else:
            audio_only.append(item)

    def best_fitting() -> _Option | None:
        options: list[_Option] = []
        for fmt, _, size in combined:
            if size is not None and size <= max_bytes:
                options.append(_combined_option(fmt, size))

        videos = sorted(video_only, key=lambda item: _video_quality(item[0]), reverse=True)
        for video, _, video_size in videos:
            if video_size is None or video_size > max_bytes:
                continue
            remaining = max_bytes - video_size
            fitting_audio = [
                item for item in audio_only
                if item[2] is not None and item[2] <= remaining
            ]
            if not fitting_audio:
                continue
            audio, _, audio_size = max(fitting_audio, key=lambda item: _audio_quality(item[0]))
            options.append(_merged_option(video, audio, video_size + (audio_size or 0)))

        if not options:
            return None
        return max(options, key=lambda option: (option.quality, int(option.merged)))

    def best_without_known_size() -> _Option | None:
        options: list[_Option] = []
        for fmt, _, size in combined:
            if size is None or size <= max_bytes:
                options.append(_combined_option(fmt, size))

        videos = sorted(video_only, key=lambda item: _video_quality(item[0]), reverse=True)
        for video, _, video_size in videos:
            if video_size is not None and video_size > max_bytes:
                continue
            remaining = None if video_size is None else max_bytes - video_size
            fitting_audio = [
                item for item in audio_only
                if (item[2] is None or item[2] <= max_bytes)
                and (item[2] is None or remaining is None or item[2] <= remaining)
            ]
            if not fitting_audio:
                continue
            audio, _, audio_size = max(fitting_audio, key=lambda item: _audio_quality(item[0]))
            total = None if video_size is None or audio_size is None else video_size + audio_size
            options.append(_merged_option(video, audio, total))

        if not options:
            return None
        return max(options, key=lambda option: (option.quality, int(option.merged)))

    fitting = best_fitting()
    unknown = best_without_known_size()
    if fitting and unknown:
        # Больше качества — лучше; при равенстве предпочитаем проверенный размер.
        if (unknown.quality, int(unknown.merged)) > (fitting.quality, int(fitting.merged)):
            return unknown
        return fitting
    return fitting or unknown


def _base_options(cookies_file: str | None, proxy: str | None) -> dict[str, Any]:
    options: dict[str, Any] = {
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "noplaylist": True,
        "cachedir": False,
        "playlistend": 1,
        "retries": 3,
        "fragment_retries": 3,
        "extractor_retries": 2,
        "file_access_retries": 3,
        "socket_timeout": 30,
        "concurrent_fragment_downloads": 3,
        "format_sort": list(_FORMAT_SORT),
        "logger": _YtDlpLogger(),
    }
    if cookies_file:
        options["cookiefile"] = str(cookies_file)
    if proxy:
        options["proxy"] = proxy
    return options


def _ensure_supported(info: dict[str, Any]) -> None:
    if not isinstance(info, dict):
        raise MediaDownloadError("Сайт не вернул информацию о видео.")

    is_playlist = info.get("_type") in ("playlist", "multi_video") or (
        info.get("entries") is not None and not info.get("formats")
    )
    if is_playlist:
        raise MediaDownloadError(
            "Это плейлист. Бот скачивает только отдельные ролики — пришли ссылку на одно видео."
        )
    if info.get("is_live") or info.get("live_status") == "is_live":
        raise MediaDownloadError("Прямые эфиры не поддерживаются. Дождись окончания трансляции.")
    if info.get("live_status") == "is_upcoming":
        raise MediaDownloadError("Это запланированная трансляция — она ещё не началась.")


def _probe(url: str, base_options: dict[str, Any]) -> dict[str, Any]:
    options = dict(base_options)
    options["skip_download"] = True
    try:
        with yt_dlp.YoutubeDL(options) as ydl:
            info = ydl.extract_info(url, download=False)
    except YoutubeDLError as exc:
        raise MediaDownloadError(_humanize_error(exc)) from exc
    except OSError as exc:
        raise MediaDownloadError(f"Ошибка файловой системы: {exc}") from exc

    _ensure_supported(info)
    return info


def _pick_output_file(job_dir: Path, preferred_ext: str | None = None) -> Path:
    files: list[tuple[Path, int]] = []
    for path in job_dir.rglob("*"):
        if not path.is_file():
            continue
        name = path.name
        if name.startswith(".") or name.endswith((".part", ".ytdl", ".temp", ".tmp", ".json")):
            continue
        try:
            size = path.stat().st_size
        except OSError:
            continue
        if size > 0:
            files.append((path, size))

    if not files:
        raise MediaDownloadError("Сайт не отдал файл. Попробуй ещё раз позже.")

    if preferred_ext:
        preferred = [item for item in files if item[0].suffix.lower() == preferred_ext]
        if preferred:
            files = preferred

    return max(files, key=lambda item: item[1])[0]


def _download_attempt(
    url: str,
    base_options: dict[str, Any],
    *,
    format_spec: str,
    job_dir: Path,
    audio_bitrate: int | None = None,
) -> tuple[dict[str, Any], Path]:
    options = dict(base_options)
    options.update(
        {
            "skip_download": False,
            "format": format_spec,
            "outtmpl": str(job_dir / "media.%(ext)s"),
            "overwrites": True,
        }
    )
    if audio_bitrate is None:
        # Склеиваем лучшие видеодорожку и аудио в MP4.
        options["merge_output_format"] = "mp4"
    else:
        options["postprocessors"] = [
            {
                "key": "FFmpegExtractAudio",
                "preferredcodec": "mp3",
                "preferredquality": str(audio_bitrate),
            }
        ]

    try:
        with yt_dlp.YoutubeDL(options) as ydl:
            data = ydl.extract_info(url, download=True)
    except YoutubeDLError as exc:
        raise MediaDownloadError(_humanize_error(exc)) from exc
    except OSError as exc:
        raise MediaDownloadError(f"Ошибка файловой системы: {exc}") from exc

    _ensure_supported(data)

    preferred_ext = ".mp3" if audio_bitrate is not None else None
    path = _pick_output_file(job_dir, preferred_ext=preferred_ext)
    return data, path


def _make_result(
    data: dict[str, Any],
    probe: dict[str, Any],
    *,
    path: Path,
    kind: Literal["video", "audio"],
    max_height: int | None,
    fallback_url: str,
) -> DownloadResult:
    title = str(data.get("title") or probe.get("title") or "Без названия").strip() or "Без названия"
    duration = _as_int(data.get("duration")) or _as_int(probe.get("duration"))
    width = _as_int(data.get("width")) or _as_int(probe.get("width"))
    height = _as_int(data.get("height")) or _as_int(probe.get("height"))
    extractor = data.get("extractor_key") or probe.get("extractor_key") or data.get("extractor")
    webpage_url = data.get("webpage_url") or probe.get("webpage_url") or fallback_url
    return DownloadResult(
        path=path,
        title=title,
        kind=kind,
        duration=duration,
        width=width,
        height=height,
        size=path.stat().st_size,
        max_height=max_height,
        extractor=str(extractor) if extractor else None,
        webpage_url=str(webpage_url),
    )


def _height_caps(max_height: int | None) -> list[int]:
    if max_height is None:
        return list(DEFAULT_VIDEO_CAPS)
    lower = [height for height in DEFAULT_VIDEO_CAPS if height < max_height]
    return [max_height, *lower]


def _has_any_video_format(info: dict[str, Any]) -> bool:
    for fmt in info.get("formats") or []:
        if (
            isinstance(fmt, dict)
            and not fmt.get("has_drm")
            and _classify_format(fmt) in ("combined", "video_only")
        ):
            return True
    return False


def _has_video_within_budget(
    info: dict[str, Any], cap: int, max_bytes: int
) -> bool:
    """Есть ли вообще видеодорожка не выше cap, которая может влезть в лимит."""
    duration = _as_float(info.get("duration"))
    for fmt in info.get("formats") or []:
        if not isinstance(fmt, dict) or fmt.get("has_drm"):
            continue
        if not _SAFE_FORMAT_ID.fullmatch(str(fmt.get("format_id") or "")):
            continue
        if _classify_format(fmt) not in ("combined", "video_only"):
            continue
        res = _resolution(fmt)
        if res and res > cap:
            continue
        size = _estimate_size(fmt, duration)
        if size is None or size <= max_bytes:
            return True
    return False


def _generic_video_format(cap: int, *, allow_any: bool = False) -> str:
    height = f"[height<=?{cap}]"
    chain = [
        f"bestvideo{height}[ext=mp4]+bestaudio[ext=m4a]",
        f"bestvideo{height}+bestaudio",
        f"best{height}[ext=mp4]",
        f"best{height}",
    ]
    # Для прямых ссылок без списка форматов высота неизвестна — разрешаем «best».
    # Если форматы известны, последний /best не нужен: он бы выбрал слишком
    # большое видео, которое мы только что отсеяли по размеру или высоте.
    if allow_any:
        chain.append("best")
    return "/".join(chain)


def _download_video(
    url: str,
    probe: dict[str, Any],
    base_options: dict[str, Any],
    *,
    max_height: int | None,
    work_root: Path,
) -> DownloadResult:
    formats = probe.get("formats") or []
    probe_ext = str(probe.get("ext") or "").lower()
    if not _has_any_video_format(probe) and (
        formats or probe_ext in _AUDIO_ONLY_EXTS
    ):
        raise MediaDownloadError(
            "На этой странице нет видео. Попробуй кнопку «🎵 MP3» — она скачает звук."
        )

    caps = _height_caps(max_height)
    if not formats:
        # Одиночный прямой файл: качество не поменять, пробуем один раз.
        caps = caps[:1]
    cap_notes: list[str] = []
    tried: set[str] = set()

    for cap in caps:
        option = select_video_format(probe, max_height=cap, max_bytes=MAX_UPLOAD_BYTES)
        if option is not None:
            format_spec = option.spec
        elif not formats:
            format_spec = _generic_video_format(cap, allow_any=True)
        elif _has_video_within_budget(probe, cap, MAX_UPLOAD_BYTES):
            # Страховка на случай необычных метаданных: пусть yt-dlp выберет сам.
            format_spec = _generic_video_format(cap)
        else:
            logger.info(
                "Для %s при %sp нет форматов в пределах лимита, пропускаю",
                _site(url), cap,
            )
            continue

        if format_spec in tried:
            # Тот же формат уже не влез в лимит — незачем качать его снова.
            continue
        tried.add(format_spec)

        job_dir = Path(tempfile.mkdtemp(prefix=f"v{cap}-", dir=work_root))
        keep = False
        try:
            data, path = _download_attempt(
                url, base_options, format_spec=format_spec, job_dir=job_dir
            )
            size = path.stat().st_size
            if size > MAX_UPLOAD_BYTES:
                cap_notes.append(f"{cap}p — {size / 1024 / 1024:.1f} МБ")
                logger.info(
                    "Файл для %s не влез в лимит при %s (%.1f МБ), пробую ниже",
                    _site(url), cap, size / 1024 / 1024,
                )
                continue

            result = _make_result(
                data, probe, path=path, kind="video", max_height=max_height, fallback_url=url
            )
            keep = True
            return result
        finally:
            if not keep:
                shutil.rmtree(job_dir, ignore_errors=True)

    details = f" ({'; '.join(cap_notes)})" if cap_notes else ""
    raise MediaDownloadError(
        f"Видео не помещается в лимит 48 МБ даже в минимальном качестве{details}. "
        "Попробуй кнопку «🎵 MP3» или выбери ролик покороче."
    )


def _download_audio(
    url: str,
    probe: dict[str, Any],
    base_options: dict[str, Any],
    *,
    max_height: int | None,
    work_root: Path,
) -> DownloadResult:
    for bitrate in AUDIO_BITRATES:
        job_dir = Path(tempfile.mkdtemp(prefix=f"a{bitrate}-", dir=work_root))
        keep = False
        try:
            data, path = _download_attempt(
                url,
                base_options,
                format_spec="bestaudio/best",
                job_dir=job_dir,
                audio_bitrate=bitrate,
            )
            size = path.stat().st_size
            if size > MAX_UPLOAD_BYTES:
                logger.info(
                    "MP3 для %s не влез в лимит при %s кбит/с (%.1f МБ), пробую ниже",
                    _site(url), bitrate, size / 1024 / 1024,
                )
                continue

            result = _make_result(
                data, probe, path=path, kind="audio", max_height=max_height, fallback_url=url
            )
            keep = True
            return result
        finally:
            if not keep:
                shutil.rmtree(job_dir, ignore_errors=True)

    raise MediaDownloadError(
        "Аудио не помещается в лимит 48 МБ даже при 48 кбит/с. "
        "Это очень длинная запись — попробуй ролик покороче."
    )


def download_media(
    url: str,
    *,
    mode: Literal["video", "audio"] = "video",
    max_height: int | None = None,
    work_root: str | Path,
    cookies_file: str | None = None,
    proxy: str | None = None,
) -> DownloadResult:
    """Скачивает видео или аудио и возвращает информацию о готовом файле.

    ``mode="video"`` и ``max_height=None`` означают «лучшее качество до 48 МБ».
    ``mode="audio"`` всегда конвертирует звук в MP3 через ffmpeg.
    Вызывающий код отвечает за удаление каталога ``result.path.parent``.
    """
    work_root = Path(work_root)
    work_root.mkdir(parents=True, exist_ok=True)
    base_options = _base_options(cookies_file, proxy)
    probe = _probe(url, base_options)

    if mode == "audio":
        return _download_audio(
            url, probe, base_options, max_height=None, work_root=work_root
        )
    if mode == "video":
        return _download_video(
            url, probe, base_options, max_height=max_height, work_root=work_root
        )
    raise ValueError(f"Неизвестный режим скачивания: {mode!r}")


def _humanize_error(exc: BaseException) -> str:
    """Превращает техническую ошибку yt-dlp в понятное сообщение."""
    raw = _ANSI_RE.sub("", str(exc)).strip()
    low = raw.lower()

    if "ffmpeg" in low and any(
        part in low
        for part in ("not found", "not installed", "ffprobe", "ffmpeg-location", "install")
    ):
        return "На сервере не установлен ffmpeg — без него нельзя склеить видео со звуком и сделать MP3."
    if "netscape" in low or ("cookie" in low and any(
        part in low for part in ("format", "invalid", "parse", "load", "does not look")
    )):
        return "Файл cookies не подошёл: нужен файл в формате Netscape (cookies.txt)."
    if "sign in to confirm" in low or "not a bot" in low or "confirm you" in low or "bot check" in low:
        return (
            "Сайт требует подтвердить, что ты не бот. Для YouTube на GitHub Actions "
            "обычно помогают cookies (секрет YTDLP_COOKIES_BASE64) или другой IP (YTDLP_PROXY)."
        )
    if "age" in low and any(part in low for part in ("restrict", "confirm", "verify")):
        return "Видео с возрастным ограничением. Без cookies сайта его не скачать."
    if "private video" in low or "video is private" in low or "this video is private" in low:
        return "Это приватное видео — без cookies владельца его не скачать."
    if any(
        part in low
        for part in (
            "login required",
            "login_required",
            "requires authentication",
            "please log in",
            "you need to log in",
            "sign in to view",
            "not logged in",
            "cookies",
        )
    ):
        return "Сайт требует вход. Добавь cookies сайта в секрет YTDLP_COOKIES_BASE64 (инструкция в README)."
    if "drm" in low:
        return "Видео защищено DRM — такие ролики скачать нельзя."
    if "unsupported url" in low or "no suitable extractor" in low:
        return "Не удалось распознать ссылку. Проверь, что это ссылка на видео с поддерживаемого сайта."
    if (
        "requested format is not available" in low
        or "no video formats found" in low
        or "no video formats" in low
        or "no formats found" in low
    ):
        return "Не нашёл подходящий формат. Попробуй другое качество или кнопку «🎵 MP3»."
    if "http error 429" in low or "too many requests" in low or "rate limit" in low:
        return "Сайт временно ограничил запросы (слишком много попыток). Попробуй позже."
    if "http error 403" in low or "forbidden" in low:
        return "Сайт запретил скачивание (403). Часто помогают cookies или другой IP."
    if "http error 404" in low or "404: not found" in low:
        return "Страница не найдена (404). Проверь ссылку."
    if any(
        part in low
        for part in (
            "timed out",
            "timeout",
            "connection",
            "getaddrinfo",
            "name resolution",
            "network is unreachable",
            "temporary failure",
            "unable to download",
        )
    ):
        return "Сайт не отвечает или проблема с сетью. Попробуй ещё раз чуть позже."
    if any(
        part in low
        for part in (
            "video unavailable",
            "has been removed",
            "does not exist",
            "geo restrict",
            "not available in your country",
            "content is not available",
            "this video is not available",
        )
    ):
        return "Видео недоступно: удалено, скрыто или ограничено по региону."
    if "no space left" in low:
        return "На сервере закончилось место для загрузки."

    clean = re.sub(r"^error:\s*", "", raw, flags=re.IGNORECASE).strip()
    clean = " ".join(clean.split())
    if len(clean) > 260:
        clean = clean[:259] + "…"
    if not clean:
        return "Не удалось скачать видео. Попробуй ещё раз позже."
    return f"Не удалось скачать: {clean}"
