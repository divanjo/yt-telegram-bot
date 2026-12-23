"""Telegram-бот: скачивает видео и аудио по ссылке через yt-dlp."""

from __future__ import annotations

import asyncio
import base64
import binascii
import json
import logging
import math
import os
import re
import secrets
import shutil
import sys
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

from telegram import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import BadRequest, RetryAfter, TelegramError
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from downloader import DownloadResult, MediaDownloadError, download_media

logger = logging.getLogger(__name__)

WELCOME_TEXT = (
    "👋 Привет! Я скачиваю видео и аудио с YouTube, TikTok, Instagram, "
    "X (Twitter), VK, Rutube и других сайтов, которые поддерживает yt-dlp.\n\n"
    "Как пользоваться:\n"
    "1. Пришли ссылку на ролик (можно вместе с текстом).\n"
    "2. Выбери качество кнопкой.\n"
    "3. Подожди — пришлю готовый файл прямо в чат.\n\n"
    "Что важно знать:\n"
    "• файлы — до 48 МБ (лимит Telegram Bot API — 50 МБ);\n"
    "• только отдельные ролики: без плейлистов и прямых эфиров;\n"
    "• приватные, возрастные и некоторые видео требуют cookies сайта.\n\n"
    "Команды: /help — подсказка, /id — твой Telegram ID."
)

HELP_TEXT = (
    "📖 Как пользоваться ботом\n\n"
    "1. Пришли ссылку на видео. Например:\n"
    "https://www.youtube.com/watch?v=...\n"
    "https://www.tiktok.com/@user/video/...\n"
    "https://www.instagram.com/reel/...\n\n"
    "2. Выбери, что скачать:\n"
    "• «Лучшее» — самый подходящий по качеству файл до 48 МБ;\n"
    "• «1080p», «720p», «360p» — ограничение по качеству;\n"
    "• «MP3» — только звук в MP3 (192 кбит/с).\n\n"
    "3. Если выбранное качество не помещается в 48 МБ, бот сам попробует "
    "качество пониже. Если не помещается даже минимальное — пришлю ошибку.\n\n"
    "Ограничения:\n"
    "• плейлисты и прямые эфиры не поддерживаются;\n"
    "• Instagram, TikTok и YouTube могут требовать cookies для некоторых роликов;\n"
    "• бот не обходит DRM и платные подписки.\n\n"
    "Команды: /start — начать, /help — эта справка, /id — твой Telegram ID."
)

NO_URL_TEXT = (
    "Пришли ссылку на видео — например, https://www.youtube.com/watch?v=...\n"
    "Я поддерживаю YouTube, TikTok, Instagram, X (Twitter), VK, Rutube "
    "и другие сайты, с которыми работает yt-dlp."
)

URL_RE = re.compile(r"https?://[^\s<>\"']+", re.IGNORECASE)
CALLBACK_RE = re.compile(
    r"^dl:([A-Za-z0-9_-]{4,24}):(best|audio|video:(?:144|240|360|480|720|1080))$"
)

PENDING_TTL_SECONDS = 30 * 60
MAX_PENDING_PER_USER = 8
MAX_PENDING_TOTAL = 2000
_TRAILING_URL_CHARS = ".,;:!?…)]}»”\"'"


@dataclass(frozen=True)
class Config:
    token: str
    allowed_user_ids: frozenset[int] | None
    proxy: str | None
    cookies_file: str | None
    cookies_temp_path: str | None
    work_root: Path
    max_concurrent: int
    cooldown_seconds: float
    max_jobs_per_user: int
    max_runtime_seconds: int
    oneshot: bool = False


@dataclass
class PendingRequest:
    user_id: int
    url: str
    created_at: float


@dataclass
class Runtime:
    config: Config
    semaphore: asyncio.Semaphore
    oneshot: bool = False
    pending: dict[str, PendingRequest] = field(default_factory=dict)
    cooldowns: dict[int, float] = field(default_factory=dict)
    active_jobs: dict[int, int] = field(default_factory=dict)
    tasks: set[asyncio.Task[Any]] = field(default_factory=set)


# ---------------------------------------------------------------------------
# Вспомогательные функции (их же проверяют тесты)
# ---------------------------------------------------------------------------


def extract_url(text: str | None) -> str | None:
    """Возвращает первую http(s)-ссылку из текста, очищенную от знаков препинания."""
    if not text:
        return None
    match = URL_RE.search(text)
    if not match:
        return None

    url = match.group(0)
    while url and url[-1] in _TRAILING_URL_CHARS:
        # Не отрезаем закрывающую скобку, если внутри ссылки есть парная открывающая.
        if url[-1] == ")" and url.count("(") >= url.count(")"):
            break
        if url[-1] == "]" and url.count("[") >= url.count("]"):
            break
        url = url[:-1]

    if not url:
        return None
    try:
        parsed = urlsplit(url)
        hostname = parsed.hostname
    except ValueError:
        return None
    if parsed.scheme.lower() not in ("http", "https") or not hostname:
        return None
    return url


def parse_allowed_ids(raw: str | None) -> frozenset[int] | None:
    """Разбирает список Telegram ID через запятую/пробел. Пустой список = доступ всем."""
    if not raw or not raw.strip():
        return None
    ids: set[int] = set()
    for part in re.split(r"[\s,;]+", raw.strip()):
        if not part:
            continue
        if not re.fullmatch(r"[0-9]+", part) or int(part) <= 0:
            raise ValueError(
                f"TELEGRAM_ALLOWED_USER_IDS: «{part}» не похоже на числовой Telegram ID"
            )
        ids.add(int(part))
    return frozenset(ids) if ids else None


def decode_cookies_base64(raw: str) -> bytes:
    """Декодирует cookies.txt из base64 и проверяет, что это похоже на Netscape cookies."""
    compact = "".join(raw.split())
    if not compact:
        raise ValueError("YTDLP_COOKIES_BASE64 пуст")
    try:
        data = base64.b64decode(compact, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ValueError("YTDLP_COOKIES_BASE64 не является корректным base64") from exc
    if not data:
        raise ValueError("YTDLP_COOKIES_BASE64 декодируется в пустой файл")
    if len(data) > 5 * 1024 * 1024:
        raise ValueError("YTDLP_COOKIES_BASE64 слишком большой (ожидается файл до 5 МБ)")
    if b"\t" not in data:
        raise ValueError(
            "внутри YTDLP_COOKIES_BASE64 нет cookies в формате Netscape "
            "(ожидается cookies.txt со строками через табуляцию)"
        )
    return data


def is_allowed(config: Config, user_id: int) -> bool:
    return config.allowed_user_ids is None or user_id in config.allowed_user_ids


def _one_line(text: str) -> str:
    return " ".join(str(text).split())


def _truncate(text: str, limit: int) -> str:
    if limit <= 0:
        return ""
    if len(text) <= limit:
        return text
    if limit == 1:
        return "…"
    return text[: limit - 1].rstrip() + "…"


def format_size(size_bytes: int) -> str:
    if size_bytes >= 1024 * 1024:
        return f"{size_bytes / 1024 / 1024:.1f}".replace(".", ",") + " МБ"
    if size_bytes >= 1024:
        return f"{size_bytes / 1024:.0f} КБ"
    return f"{size_bytes} Б"


def format_duration(seconds: int | None) -> str | None:
    if not seconds or seconds <= 0:
        return None
    total = int(seconds)
    hours, remainder = divmod(total, 3600)
    minutes, secs = divmod(remainder, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes}:{secs:02d}"


def build_caption(result: DownloadResult) -> str:
    """Короткая подпись к файлу. Обычный текст, без parse_mode."""
    details: list[str] = []
    duration = format_duration(result.duration)
    if duration:
        details.append(f"⏱ {duration}")
    details.append(f"📦 {format_size(result.size)}")
    if result.kind == "video" and result.width and result.height:
        details.append(f"📐 {result.width}×{result.height}")

    source = _one_line(result.extractor or "")[:40]
    suffix = "\n\n" + " · ".join(details) + (f"\n🌐 {source}" if source else "")
    title = _one_line(result.title) or "Без названия"
    title = _truncate(title, max(20, 1024 - len(suffix)))
    return title + suffix


def access_denied_text(user_id: int) -> str:
    return (
        "⛔ Доступ к боту ограничен.\n"
        f"Твой Telegram ID: {user_id}.\n"
        "Попроси администратора добавить его в секрет TELEGRAM_ALLOWED_USER_IDS."
    )


def quality_keyboard(token: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    "✨ Лучшее (до 48 МБ)", callback_data=f"dl:{token}:best"
                )
            ],
            [
                InlineKeyboardButton("🎬 1080p", callback_data=f"dl:{token}:video:1080"),
                InlineKeyboardButton("🎬 720p", callback_data=f"dl:{token}:video:720"),
                InlineKeyboardButton("🎬 360p", callback_data=f"dl:{token}:video:360"),
            ],
            [InlineKeyboardButton("🎵 MP3 (аудио)", callback_data=f"dl:{token}:audio")],
        ]
    )


def parse_callback(data: str | None) -> tuple[str, Literal["video", "audio"], int | None, str] | None:
    """Разбирает callback_data кнопки в (token, mode, max_height, подпись)."""
    if not data:
        return None
    match = CALLBACK_RE.fullmatch(data)
    if not match:
        return None
    token, action = match.group(1), match.group(2)
    if action == "best":
        return token, "video", None, "✨ Лучшее качество"
    if action == "audio":
        return token, "audio", None, "🎵 MP3"
    height = int(action.split(":", 1)[1])
    return token, "video", height, f"🎬 до {height}p"


# ---------------------------------------------------------------------------
# Конфигурация
# ---------------------------------------------------------------------------


def _env_int(name: str, default: int, *, minimum: int, maximum: int) -> int:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise RuntimeError(f"{name} должно быть целым числом, а сейчас: {raw!r}") from exc
    if not minimum <= value <= maximum:
        raise RuntimeError(f"{name} должно быть от {minimum} до {maximum}, а сейчас: {value}")
    return value


def _env_float(name: str, default: float, *, minimum: float, maximum: float) -> float:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError as exc:
        raise RuntimeError(f"{name} должно быть числом, а сейчас: {raw!r}") from exc
    if not minimum <= value <= maximum:
        raise RuntimeError(f"{name} должно быть от {minimum} до {maximum}, а сейчас: {value}")
    return value


def _prepare_cookies() -> tuple[str | None, str | None]:
    """Возвращает (путь к cookies, путь к временному файлу для удаления)."""
    raw_b64 = os.getenv("YTDLP_COOKIES_BASE64", "").strip()
    if raw_b64:
        try:
            data = decode_cookies_base64(raw_b64)
        except ValueError as exc:
            raise RuntimeError(str(exc)) from exc

        fd, path = tempfile.mkstemp(prefix="ytdlp-cookies-", suffix=".txt")
        try:
            with os.fdopen(fd, "wb") as file:
                file.write(data)
            try:
                os.chmod(path, 0o600)
            except OSError:
                pass
        except Exception:
            Path(path).unlink(missing_ok=True)
            raise
        return path, path

    raw_file = os.getenv("YTDLP_COOKIES_FILE", "").strip()
    if raw_file:
        cookie_path = Path(raw_file).expanduser()
        if not cookie_path.is_file():
            raise RuntimeError(f"YTDLP_COOKIES_FILE: файл не найден: {cookie_path}")
        return str(cookie_path), None
    return None, None


def load_config(*, oneshot: bool = False) -> Config:
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        raise RuntimeError(
            "Не задан TELEGRAM_BOT_TOKEN. Добавь токен бота в секреты GitHub "
            "или в переменные окружения."
        )

    try:
        allowed_ids = parse_allowed_ids(os.getenv("TELEGRAM_ALLOWED_USER_IDS"))
    except ValueError as exc:
        raise RuntimeError(str(exc)) from exc

    max_concurrent = _env_int("MAX_CONCURRENT_DOWNLOADS", 2, minimum=1, maximum=8)
    cooldown = _env_float("USER_COOLDOWN_SECONDS", 10.0, minimum=0.0, maximum=600.0)
    max_jobs = _env_int("MAX_ACTIVE_JOBS_PER_USER", 2, minimum=1, maximum=5)
    # В одноразовом режиме бот обрабатывает одно обновление и выходит,
    # поэтому таймер максимального времени работы не нужен.
    max_runtime = (
        0 if oneshot else _env_int("BOT_MAX_RUNTIME_SECONDS", 0, minimum=0, maximum=6 * 60 * 60)
    )

    raw_dir = os.getenv("DOWNLOAD_DIR", "").strip()
    base_dir = (
        Path(raw_dir).expanduser()
        if raw_dir
        else Path(tempfile.gettempdir()) / "yt-telegram-bot"
    )
    # Отдельный подкаталог на каждый запуск: при очистке не заденем чужие файлы.
    work_root = base_dir / f"run-{secrets.token_hex(4)}"

    cookies_file, cookies_temp = _prepare_cookies()
    proxy = os.getenv("YTDLP_PROXY", "").strip() or None

    try:
        work_root.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        if cookies_temp:
            Path(cookies_temp).unlink(missing_ok=True)
        raise RuntimeError(
            f"Не удалось создать каталог для загрузок {work_root}: {exc}"
        ) from exc

    return Config(
        token=token,
        allowed_user_ids=allowed_ids,
        proxy=proxy,
        cookies_file=cookies_file,
        cookies_temp_path=cookies_temp,
        work_root=work_root,
        max_concurrent=max_concurrent,
        cooldown_seconds=cooldown,
        max_jobs_per_user=max_jobs,
        max_runtime_seconds=max_runtime,
        oneshot=oneshot,
    )


# ---------------------------------------------------------------------------
# Telegram-хендлеры
# ---------------------------------------------------------------------------


def _runtime(context: ContextTypes.DEFAULT_TYPE) -> Runtime:
    return context.bot_data["runtime"]


def _purge_pending(runtime: Runtime, now: float) -> None:
    expired = [
        token
        for token, request in runtime.pending.items()
        if now - request.created_at > PENDING_TTL_SECONDS
    ]
    for token in expired:
        runtime.pending.pop(token, None)


async def _safe_edit(
    context: ContextTypes.DEFAULT_TYPE, chat_id: int, message_id: int, text: str
) -> None:
    try:
        await context.bot.edit_message_text(chat_id=chat_id, message_id=message_id, text=text)
    except TelegramError as exc:
        # Сообщение могло быть удалено, или текст не изменился — это не критично.
        logger.debug("Не удалось обновить статус сообщения: %s", exc)


async def _safe_answer(query: CallbackQuery, text: str | None = None, *, show_alert: bool = False) -> None:
    try:
        await query.answer(text, show_alert=show_alert)
    except TelegramError as exc:
        # Например, пользователь нажал очень старую кнопку — Telegram уже не
        # принимает ответ, но саму загрузку это не должно ломать.
        logger.debug("Не удалось ответить на нажатие кнопки: %s", exc)


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    user = update.effective_user
    if message is None or user is None:
        return
    runtime = _runtime(context)
    if not is_allowed(runtime.config, user.id):
        await message.reply_text(access_denied_text(user.id))
        return
    await message.reply_text(WELCOME_TEXT)


async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    user = update.effective_user
    if message is None or user is None:
        return
    runtime = _runtime(context)
    if not is_allowed(runtime.config, user.id):
        await message.reply_text(access_denied_text(user.id))
        return
    await message.reply_text(HELP_TEXT)


async def cmd_id(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    user = update.effective_user
    chat = update.effective_chat
    if message is None or user is None or chat is None:
        return
    await message.reply_text(
        f"👤 Твой Telegram ID: {user.id}\n"
        f"💬 ID этого чата: {chat.id}\n\n"
        "Если бот работает по белому списку, добавь ID пользователя "
        "в секрет TELEGRAM_ALLOWED_USER_IDS."
    )


async def on_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    user = update.effective_user
    chat = update.effective_chat
    if message is None or user is None or chat is None or not message.text:
        return

    runtime = _runtime(context)
    if not is_allowed(runtime.config, user.id):
        await message.reply_text(access_denied_text(user.id))
        return

    url = extract_url(message.text)
    if url is None:
        await message.reply_text(NO_URL_TEXT)
        return

    now = time.time()
    _purge_pending(runtime, now)

    # Не даём одному пользователю копить много ссылок, а публичному боту — память.
    mine = sorted(
        (request.created_at, token)
        for token, request in runtime.pending.items()
        if request.user_id == user.id
    )
    while len(mine) >= MAX_PENDING_PER_USER:
        _, oldest_token = mine.pop(0)
        runtime.pending.pop(oldest_token, None)

    if len(runtime.pending) >= MAX_PENDING_TOTAL:
        oldest = sorted(runtime.pending.items(), key=lambda item: item[1].created_at)[:100]
        for old_token, _ in oldest:
            runtime.pending.pop(old_token, None)

    token = secrets.token_urlsafe(6)
    while token in runtime.pending:
        token = secrets.token_urlsafe(6)
    runtime.pending[token] = PendingRequest(user_id=user.id, url=url, created_at=now)

    try:
        host = urlsplit(url).hostname or "сайт"
    except ValueError:
        host = "сайт"

    # Ссылку показываем в тексте сообщения: в одноразовом режиме (GitHub Actions)
    # состояние между запусками не хранится, и при нажатии кнопки бот достанет
    # URL из callback_query.message.text.
    await message.reply_text(
        f"🔗 Ссылка принята ({host}):\n{url}\n\n"
        "Что скачать? Файл должен быть не больше 48 МБ — если выбранное качество "
        "не поместится, бот автоматически попробует качество пониже.",
        reply_markup=quality_keyboard(token),
        disable_web_page_preview=True,
    )


async def on_quality(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if query is None:
        return
    runtime = _runtime(context)
    user = query.from_user

    if not is_allowed(runtime.config, user.id):
        await _safe_answer(query, "⛔ Доступ к боту ограничен.", show_alert=True)
        return

    parsed = parse_callback(query.data)
    if parsed is None:
        await _safe_answer(query, "Непонятная кнопка. Пришли ссылку заново.", show_alert=True)
        return
    token, mode, max_height, label = parsed

    message = query.message
    if message is None:
        await _safe_answer(query, "Сообщение недоступно — пришли ссылку заново.", show_alert=True)
        return
    chat_id = message.chat.id
    message_id = message.message_id

    now_wall = time.time()
    if runtime.oneshot:
        # Одноразовый запуск: в памяти нет pending-словаря с прошлого запуска.
        # Восстанавливаем ссылку из текста сообщения с кнопками. Кнопки есть
        # только в личном чате этого же пользователя, поэтому чужие их нажать
        # не могут. Токен в callback_data всё равно проверен parse_callback.
        chat = getattr(message, "chat", None)
        if (
            getattr(chat, "type", None) != "private"
            or getattr(chat, "id", None) != user.id
        ):
            await _safe_answer(
                query, "Эта кнопка доступна только в личном чате.", show_alert=True
            )
            return
        url = extract_url(getattr(message, "text", None))
        if url is None:
            await _safe_answer(
                query, "Не вижу ссылку в сообщении. Пришли её ещё раз.", show_alert=True
            )
            return
        request = PendingRequest(user_id=user.id, url=url, created_at=now_wall)
    else:
        request = runtime.pending.get(token)
        if request is None or now_wall - request.created_at > PENDING_TTL_SECONDS:
            runtime.pending.pop(token, None)
            await _safe_answer(query, "Ссылка устарела. Пришли её ещё раз.", show_alert=True)
            return
        if request.user_id != user.id:
            await _safe_answer(query, "Эта кнопка относится к чужой ссылке.", show_alert=True)
            return

    # Проверки и изменение состояния идут до первого await — гонок между
    # одновременными нажатиями кнопки не будет.
    now = time.monotonic()
    last_started = runtime.cooldowns.get(user.id, 0.0)
    wait_left = runtime.config.cooldown_seconds - (now - last_started)
    if wait_left > 0:
        await _safe_answer(
            query,
            f"Подожди ещё {math.ceil(wait_left)} с перед следующей загрузкой.",
            show_alert=True,
        )
        return
    if runtime.active_jobs.get(user.id, 0) >= runtime.config.max_jobs_per_user:
        await _safe_answer(
            query,
            "Сначала дождись окончания текущей загрузки — потом можно запустить новую.",
            show_alert=True,
        )
        return

    runtime.pending.pop(token, None)
    runtime.cooldowns[user.id] = now
    runtime.active_jobs[user.id] = runtime.active_jobs.get(user.id, 0) + 1

    await _safe_answer(query)
    await _safe_edit(context, chat_id, message_id, f"⏳ {label}: в очереди…")

    coroutine = _run_download_job(
        context,
        runtime,
        chat_id=chat_id,
        message_id=message_id,
        user_id=user.id,
        url=request.url,
        mode=mode,
        max_height=max_height,
        label=label,
    )
    if runtime.oneshot:
        # Application.create_task рассчитан на постоянно запущенный Application
        # и предупреждает, что не дождётся задачи. В одноразовом режиме задачи
        # ждёт _process_one_update, поэтому создаём их напрямую.
        task = asyncio.create_task(coroutine, name=f"download-{user.id}")
    else:
        task = context.application.create_task(
            coroutine,
            name=f"download-{user.id}",
        )
    # Одноразовый запуск ждёт завершения этих задач перед выходом.
    runtime.tasks.add(task)
    task.add_done_callback(runtime.tasks.discard)


async def _send_result(
    context: ContextTypes.DEFAULT_TYPE, chat_id: int, result: DownloadResult, caption: str
) -> None:
    bot = context.bot
    if result.kind == "audio":
        with result.path.open("rb") as file:
            await bot.send_audio(
                chat_id=chat_id,
                audio=file,
                caption=caption,
                title=_truncate(_one_line(result.title) or "Аудио", 64),
                duration=result.duration,
                read_timeout=120,
                write_timeout=300,
            )
        return

    with result.path.open("rb") as file:
        try:
            await bot.send_video(
                chat_id=chat_id,
                video=file,
                caption=caption,
                duration=result.duration,
                width=result.width or None,
                height=result.height or None,
                supports_streaming=True,
                read_timeout=120,
                write_timeout=300,
            )
        except BadRequest as exc:
            # Некоторые кодеки/контейнеры Telegram не умеет показывать как видео.
            # Тот же файл документом обычно отправляется без проблем.
            logger.warning("Telegram отклонил send_video (%s), отправляю документом", exc)
            file.seek(0)
            await bot.send_document(
                chat_id=chat_id,
                document=file,
                caption=caption,
                read_timeout=120,
                write_timeout=300,
            )


async def _run_download_job(
    context: ContextTypes.DEFAULT_TYPE,
    runtime: Runtime,
    *,
    chat_id: int,
    message_id: int,
    user_id: int,
    url: str,
    mode: Literal["video", "audio"],
    max_height: int | None,
    label: str,
) -> None:
    result: DownloadResult | None = None
    try:
        if runtime.semaphore.locked():
            await _safe_edit(context, chat_id, message_id, f"⏳ {label}: в очереди…")

        async with runtime.semaphore:
            await _safe_edit(context, chat_id, message_id, f"⬇️ {label}: скачиваю…")
            logger.info(
                "Старт загрузки: user=%s mode=%s max_height=%s host=%s",
                user_id, mode, max_height, urlsplit(url).hostname or "unknown",
            )
            result = await asyncio.to_thread(
                download_media,
                url,
                mode=mode,
                max_height=max_height,
                work_root=runtime.config.work_root,
                cookies_file=runtime.config.cookies_file,
                proxy=runtime.config.proxy,
            )

        await _safe_edit(context, chat_id, message_id, "📤 Отправляю файл в Telegram…")
        await _send_result(context, chat_id, result, build_caption(result))

        done_title = _truncate(_one_line(result.title) or "Без названия", 110)
        await _safe_edit(context, chat_id, message_id, f"✅ Готово: {done_title}")
        logger.info(
            "Загрузка завершена: user=%s kind=%s size=%s",
            user_id, result.kind, result.size,
        )

    except MediaDownloadError as exc:
        logger.warning(
            "Ошибка загрузки: user=%s host=%s: %s",
            user_id, urlsplit(url).hostname or "unknown", exc,
        )
        await _safe_edit(context, chat_id, message_id, f"❌ {exc}")
    except RetryAfter as exc:
        logger.warning("Telegram RetryAfter при отправке: %s", exc.retry_after)
        await _safe_edit(
            context,
            chat_id,
            message_id,
            f"⏳ Telegram просит подождать {exc.retry_after} с. Пришли ссылку ещё раз чуть позже.",
        )
    except TelegramError as exc:
        logger.exception("Ошибка Telegram при отправке файла")
        await _safe_edit(
            context,
            chat_id,
            message_id,
            f"❌ Telegram не принял файл: {_truncate(_one_line(str(exc)), 280)}",
        )
    except asyncio.CancelledError:
        logger.info("Загрузка отменена: user=%s", user_id)
        raise
    except Exception:
        logger.exception("Непредвиденная ошибка при загрузке")
        await _safe_edit(
            context, chat_id, message_id, "❌ Внутренняя ошибка. Попробуй ещё раз позже."
        )
    finally:
        if result is not None:
            shutil.rmtree(result.path.parent, ignore_errors=True)
        remaining = runtime.active_jobs.get(user_id, 1) - 1
        if remaining > 0:
            runtime.active_jobs[user_id] = remaining
        else:
            runtime.active_jobs.pop(user_id, None)


async def _post_init(application: Application) -> None:
    config: Config = application.bot_data["config"]
    application.bot_data["runtime"] = Runtime(
        config=config,
        semaphore=asyncio.Semaphore(config.max_concurrent),
        oneshot=config.oneshot,
    )

    if config.max_runtime_seconds > 0:
        loop = asyncio.get_running_loop()

        def request_stop() -> None:
            logger.info(
                "Лимит времени (%s с) достигнут — мягко останавливаю бота",
                config.max_runtime_seconds,
            )
            try:
                loop.call_soon_threadsafe(application.stop_running)
            except RuntimeError:
                # Цикл уже закрыт — завершаемся.
                pass

        timer = threading.Timer(config.max_runtime_seconds, request_stop)
        timer.daemon = True
        timer.start()
        application.bot_data["stop_timer"] = timer


async def _on_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    logger.error("Ошибка обработчика Telegram-обновления", exc_info=context.error)


def build_application(config: Config) -> Application:
    application = (
        Application.builder()
        .token(config.token)
        .concurrent_updates(True)
        .read_timeout(40)
        .write_timeout(120)
        .connect_timeout(30)
        .pool_timeout(30)
        .post_init(_post_init)
        .build()
    )
    application.bot_data["config"] = config

    application.add_handler(CommandHandler("start", cmd_start))
    application.add_handler(CommandHandler("help", cmd_help))
    application.add_handler(CommandHandler("id", cmd_id))
    application.add_handler(
        MessageHandler(
            filters.TEXT & ~filters.COMMAND & filters.ChatType.PRIVATE,
            on_text,
        )
    )
    application.add_handler(CallbackQueryHandler(on_quality, pattern=CALLBACK_RE))
    application.add_error_handler(_on_error)
    return application


def _setup_logging() -> None:
    level_name = os.getenv("LOG_LEVEL", "INFO").strip().upper()
    candidate = getattr(logging, level_name, None)
    level = candidate if isinstance(candidate, int) else logging.INFO
    logging.basicConfig(
        level=level,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)


async def _process_one_update(application: Application, raw_update: dict[str, Any]) -> None:
    """Обрабатывает одно Telegram-обновление и завершается.

    Используется в режиме GitHub Actions: вебхук принимает Cloudflare Worker
    и запускает воркфлоу через repository_dispatch. Опрос Telegram (getUpdates)
    здесь не используется, поэтому Action живёт только несколько минут.
    """
    runtime: Runtime | None = None
    initialized = False
    try:
        await application.initialize()
        initialized = True
        # initialize() не вызывает post_init — делаем это вручную.
        await _post_init(application)
        runtime = application.bot_data["runtime"]

        update = Update.de_json(raw_update, application.bot)
        logger.info("Одноразовая обработка: update_id=%s", update.update_id)
        await application.process_update(update)

        # Если это нажатие кнопки, on_quality запускает загрузку фоновой задачей.
        while runtime.tasks:
            tasks = tuple(runtime.tasks)
            results = await asyncio.gather(*tasks, return_exceptions=True)
            for result in results:
                if isinstance(result, BaseException):
                    logger.error("Фоновая задача завершилась с ошибкой", exc_info=result)
            # Даём выполниться done-callback, который убирает задачи из runtime.tasks.
            await asyncio.sleep(0)
    finally:
        if runtime is not None:
            pending_tasks = tuple(runtime.tasks)
            for task in pending_tasks:
                task.cancel()
            if pending_tasks:
                await asyncio.gather(*pending_tasks, return_exceptions=True)
        timer = application.bot_data.get("stop_timer")
        if isinstance(timer, threading.Timer):
            timer.cancel()
        if initialized:
            await application.shutdown()


def run_once(config: Config, raw_update: dict[str, Any]) -> int:
    """Синхронная обёртка для одного обновления (режим GitHub Actions)."""
    application = build_application(config)
    try:
        asyncio.run(_process_one_update(application, raw_update))
    except Exception:
        logger.exception("Ошибка одноразовой обработки обновления")
        return 1
    return 0


def main(argv: list[str] | None = None) -> int:
    _setup_logging()

    args = list(sys.argv[1:] if argv is None else argv)
    unknown = [arg for arg in args if arg not in ("--once", "--poll")]
    if unknown:
        logger.error("Неизвестные аргументы: %s. Используй --once или --poll.", " ".join(unknown))
        return 2
    if "--once" in args and "--poll" in args:
        logger.error("Нельзя одновременно указывать --once и --poll.")
        return 2
    oneshot = "--once" in args

    try:
        config = load_config(oneshot=oneshot)
    except RuntimeError as exc:
        logger.error("Ошибка конфигурации: %s", exc)
        return 2

    application: Application | None = None
    exit_code = 0
    try:
        logger.info(
            "Запуск: режим=%s, доступ=%s, параллельных загрузок=%s, cookies=%s, proxy=%s",
            "одно обновление (--once)" if config.oneshot else "опрос Telegram",
            "все пользователи" if config.allowed_user_ids is None
            else f"белый список ({len(config.allowed_user_ids)})",
            config.max_concurrent,
            "да" if config.cookies_file else "нет",
            "да" if config.proxy else "нет",
        )

        if config.oneshot:
            raw_text = os.getenv("TELEGRAM_UPDATE_JSON", "").strip()
            if not raw_text:
                logger.error("Не задан TELEGRAM_UPDATE_JSON — нечего обрабатывать.")
                exit_code = 2
            else:
                try:
                    payload = json.loads(raw_text)
                except json.JSONDecodeError as exc:
                    logger.error("TELEGRAM_UPDATE_JSON не является корректным JSON: %s", exc)
                    exit_code = 2
                else:
                    if not isinstance(payload, dict):
                        logger.error("TELEGRAM_UPDATE_JSON должен быть JSON-объектом.")
                        exit_code = 2
                    else:
                        exit_code = run_once(config, payload)
        else:
            application = build_application(config)
            application.run_polling(
                allowed_updates=Update.ALL_TYPES,
                drop_pending_updates=False,
            )
    except Exception:
        logger.exception("Бот аварийно завершился")
        exit_code = 1
    finally:
        if application is not None:
            timer = application.bot_data.get("stop_timer")
            if isinstance(timer, threading.Timer):
                timer.cancel()
        shutil.rmtree(config.work_root, ignore_errors=True)
        if config.cookies_temp_path:
            Path(config.cookies_temp_path).unlink(missing_ok=True)
        logger.info("Работа завершена")
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
