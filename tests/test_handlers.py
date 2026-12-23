"""Проверка сценариев Telegram-хендлеров без настоящего Telegram.

Вместо Telegram Bot API используется простой фейковый бот, а видео берётся
с локального HTTP-сервера из conftest.py.
"""

from __future__ import annotations

import asyncio
import shutil
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from telegram.error import BadRequest

import bot

pytestmark = pytest.mark.skipif(
    shutil.which("ffmpeg") is None, reason="нужен ffmpeg для генерации тестового видео"
)

USER_ID = 4242
CHAT_ID = 4242
MESSAGE_ID = 100


class FakeBot:
    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []
        self.edits: list[str] = []
        self.reject_video_once = False
        self.document_fallback_used = False

    async def edit_message_text(self, **kwargs: Any) -> None:
        self.edits.append(kwargs["text"])

    async def send_video(self, **kwargs: Any) -> None:
        file = kwargs["video"]
        data = file.read()
        if self.reject_video_once:
            self.reject_video_once = False
            raise BadRequest("Can't parse video")
        self.sent.append({"kind": "video", "data": data, "caption": kwargs["caption"]})

    async def send_audio(self, **kwargs: Any) -> None:
        file = kwargs["audio"]
        self.sent.append(
            {
                "kind": "audio",
                "data": file.read(),
                "caption": kwargs["caption"],
                "title": kwargs["title"],
            }
        )

    async def send_document(self, **kwargs: Any) -> None:
        file = kwargs["document"]
        self.document_fallback_used = True
        self.sent.append(
            {"kind": "document", "data": file.read(), "caption": kwargs["caption"]}
        )


class FakeApplication:
    def __init__(self) -> None:
        self.tasks: list[asyncio.Task[Any]] = []

    def create_task(self, coro: Any, name: str | None = None) -> asyncio.Task[Any]:
        task = asyncio.create_task(coro, name=name)
        self.tasks.append(task)
        return task

    async def drain(self) -> None:
        if self.tasks:
            await asyncio.gather(*self.tasks)


class FakeMessage:
    def __init__(self, text: str | None = None) -> None:
        self.chat = SimpleNamespace(id=CHAT_ID, type="private")
        self.message_id = MESSAGE_ID
        self.text = text
        self.replies: list[tuple[str, dict[str, Any]]] = []

    async def reply_text(self, text: str, **kwargs: Any) -> FakeMessage:
        self.replies.append((text, kwargs))
        return self

    async def reply(self, text: str, **kwargs: Any) -> FakeMessage:
        return await self.reply_text(text, **kwargs)


class FakeQuery:
    def __init__(self, data: str, user_id: int = USER_ID) -> None:
        self.data = data
        self.from_user = SimpleNamespace(id=user_id)
        self.message = FakeMessage()
        self.answers: list[dict[str, Any]] = []

    async def answer(self, text: str | None = None, show_alert: bool = False) -> None:
        self.answers.append({"text": text, "show_alert": show_alert})


def make_runtime(
    tmp_path: Path,
    *,
    allowed: frozenset[int] | None = frozenset({USER_ID}),
    max_concurrent: int = 1,
    cooldown: float = 0.0,
    oneshot: bool = False,
) -> bot.Runtime:
    config = bot.Config(
        token="123:TEST",
        allowed_user_ids=allowed,
        proxy=None,
        cookies_file=None,
        cookies_temp_path=None,
        work_root=tmp_path / "work",
        max_concurrent=max_concurrent,
        cooldown_seconds=cooldown,
        max_jobs_per_user=2,
        max_runtime_seconds=0,
        oneshot=oneshot,
    )
    return bot.Runtime(
        config=config,
        semaphore=asyncio.Semaphore(max_concurrent),
        oneshot=oneshot,
    )


def make_context(runtime: bot.Runtime) -> tuple[SimpleNamespace, FakeBot, FakeApplication]:
    fake_bot = FakeBot()
    fake_app = FakeApplication()
    context = SimpleNamespace(
        bot=fake_bot,
        application=fake_app,
        bot_data={"runtime": runtime},
    )
    return context, fake_bot, fake_app


def make_message_update(text: str, user_id: int = USER_ID) -> SimpleNamespace:
    message = FakeMessage(text)
    return SimpleNamespace(
        effective_message=message,
        effective_user=SimpleNamespace(id=user_id),
        effective_chat=SimpleNamespace(id=user_id, type="private"),
        callback_query=None,
    )


def make_callback_update(data: str, user_id: int = USER_ID) -> SimpleNamespace:
    query = FakeQuery(data, user_id=user_id)
    return SimpleNamespace(
        callback_query=query,
        effective_message=query.message,
        effective_user=query.from_user,
        effective_chat=SimpleNamespace(id=CHAT_ID, type="private"),
    )


def test_help_and_id_commands(tmp_path: Path) -> None:
    async def scenario() -> None:
        runtime = make_runtime(tmp_path)
        context, _, _ = make_context(runtime)

        update = make_message_update("/help")
        await bot.cmd_help(update, context)  # type: ignore[arg-type]
        assert "Как пользоваться" in update.effective_message.replies[0][0]

        update = make_message_update("/id")
        await bot.cmd_id(update, context)  # type: ignore[arg-type]
        assert str(USER_ID) in update.effective_message.replies[0][0]

    asyncio.run(scenario())


def test_url_then_video_button_end_to_end(tmp_path: Path, sample_url: str) -> None:
    async def scenario() -> None:
        runtime = make_runtime(tmp_path)
        context, fake_bot, fake_app = make_context(runtime)

        text_update = make_message_update(f"Смотри вот это видео: {sample_url}!")
        await bot.on_text(text_update, context)  # type: ignore[arg-type]

        reply_text, kwargs = text_update.effective_message.replies[0]
        assert "Ссылка принята" in reply_text
        # Ссылка должна быть в тексте, чтобы одноразовый запуск восстановил её по кнопке.
        assert sample_url in reply_text
        markup = kwargs["reply_markup"]
        best_callback = markup.inline_keyboard[0][0].callback_data

        callback_update = make_callback_update(best_callback)
        await bot.on_quality(callback_update, context)  # type: ignore[arg-type]
        await fake_app.drain()

        # Ссылка выбрана, задача запущена, но ждём результата.
        assert runtime.pending == {}
        assert runtime.active_jobs == {}
        assert len(fake_bot.sent) == 1
        sent = fake_bot.sent[0]
        assert sent["kind"] == "video"
        assert len(sent["data"]) > 0
        assert "sample" in sent["caption"]
        assert any("Скачиваю" in text or "скачиваю" in text for text in fake_bot.edits)
        assert any(text.startswith("✅ Готово: sample") for text in fake_bot.edits)
        assert list(runtime.config.work_root.iterdir()) == []

    asyncio.run(scenario())


def test_oneshot_callback_restores_url_from_prompt_text(
    tmp_path: Path, sample_url: str
) -> None:
    """Одноразовый режим: новый процесс не помнит pending, URL берётся из сообщения."""

    async def scenario() -> None:
        runtime = make_runtime(tmp_path, oneshot=True)
        context, fake_bot, _ = make_context(runtime)

        # Запуск №1: пришла ссылка, бот отвечает кнопками и завершается.
        text_update = make_message_update(f"Смотри: {sample_url}")
        await bot.on_text(text_update, context)  # type: ignore[arg-type]
        prompt_text, kwargs = text_update.effective_message.replies[0]
        assert sample_url in prompt_text
        callback = kwargs["reply_markup"].inline_keyboard[0][0].callback_data

        # Запуск №2: новый runtime без pending, пришло только нажатие кнопки.
        runtime2 = make_runtime(tmp_path, oneshot=True)
        context2, fake_bot2, _ = make_context(runtime2)
        callback_update = make_callback_update(callback)
        callback_update.callback_query.message.text = prompt_text

        await bot.on_quality(callback_update, context2)  # type: ignore[arg-type]
        await asyncio.gather(*tuple(runtime2.tasks))

        assert len(fake_bot.sent) == 0
        assert len(fake_bot2.sent) == 1
        assert fake_bot2.sent[0]["kind"] == "video"
        assert "sample" in fake_bot2.sent[0]["caption"]
        assert runtime2.tasks == set()
        assert runtime2.active_jobs == {}
        assert list(runtime2.config.work_root.iterdir()) == []

    asyncio.run(scenario())


def test_oneshot_callback_without_url_in_message_is_rejected(tmp_path: Path) -> None:
    async def scenario() -> None:
        runtime = make_runtime(tmp_path, oneshot=True)
        context, fake_bot, _ = make_context(runtime)
        callback_update = make_callback_update("dl:tok12345:best")
        callback_update.callback_query.message.text = "Тут нет ссылки"

        await bot.on_quality(callback_update, context)  # type: ignore[arg-type]

        assert callback_update.callback_query.answers[0]["show_alert"] is True
        assert "Пришли её ещё раз" in callback_update.callback_query.answers[0]["text"]
        assert runtime.active_jobs == {}
        assert fake_bot.sent == []

    asyncio.run(scenario())


def test_audio_button_end_to_end(tmp_path: Path, sample_url: str) -> None:
    async def scenario() -> None:
        runtime = make_runtime(tmp_path)
        context, fake_bot, fake_app = make_context(runtime)

        text_update = make_message_update(sample_url)
        await bot.on_text(text_update, context)  # type: ignore[arg-type]
        markup = text_update.effective_message.replies[0][1]["reply_markup"]
        audio_callback = markup.inline_keyboard[-1][0].callback_data

        callback_update = make_callback_update(audio_callback)
        await bot.on_quality(callback_update, context)  # type: ignore[arg-type]
        await fake_app.drain()

        assert len(fake_bot.sent) == 1
        sent = fake_bot.sent[0]
        assert sent["kind"] == "audio"
        assert sent["data"][:3] == b"ID3" or sent["data"][:2] in (b"\xff\xfb", b"\xff\xf3", b"\xff\xf2")
        assert sent["title"] == "sample"
        assert list(runtime.config.work_root.iterdir()) == []

    asyncio.run(scenario())


def test_bad_request_on_send_video_falls_back_to_document(
    tmp_path: Path, sample_url: str
) -> None:
    async def scenario() -> None:
        runtime = make_runtime(tmp_path)
        context, fake_bot, fake_app = make_context(runtime)
        fake_bot.reject_video_once = True

        text_update = make_message_update(sample_url)
        await bot.on_text(text_update, context)  # type: ignore[arg-type]
        best_callback = text_update.effective_message.replies[0][1][
            "reply_markup"
        ].inline_keyboard[0][0].callback_data

        await bot.on_quality(make_callback_update(best_callback), context)  # type: ignore[arg-type]
        await fake_app.drain()

        assert fake_bot.document_fallback_used is True
        assert fake_bot.sent[0]["kind"] == "document"
        assert len(fake_bot.sent[0]["data"]) > 0

    asyncio.run(scenario())


def test_denied_user_cannot_add_url_or_press_button(tmp_path: Path, sample_url: str) -> None:
    async def scenario() -> None:
        runtime = make_runtime(tmp_path, allowed=frozenset({USER_ID}))
        context, fake_bot, _ = make_context(runtime)

        text_update = make_message_update(sample_url, user_id=999)
        await bot.on_text(text_update, context)  # type: ignore[arg-type]
        assert "Доступ к боту ограничен" in text_update.effective_message.replies[0][0]
        assert runtime.pending == {}

        # Даже если пользователь как-то узнал callback, кнопка не сработает.
        callback_update = make_callback_update("dl:tok12345:best", user_id=999)
        await bot.on_quality(callback_update, context)  # type: ignore[arg-type]
        assert callback_update.callback_query.answers[0]["show_alert"] is True
        assert runtime.active_jobs == {}
        assert fake_bot.sent == []

    asyncio.run(scenario())


def test_foreign_user_cannot_use_someone_elses_button(tmp_path: Path, sample_url: str) -> None:
    async def scenario() -> None:
        runtime = make_runtime(tmp_path, allowed=None)  # бот открыт для всех
        context, _, _ = make_context(runtime)

        text_update = make_message_update(sample_url, user_id=USER_ID)
        await bot.on_text(text_update, context)  # type: ignore[arg-type]
        callback = text_update.effective_message.replies[0][1]["reply_markup"].inline_keyboard[0][0].callback_data

        callback_update = make_callback_update(callback, user_id=777)
        await bot.on_quality(callback_update, context)  # type: ignore[arg-type]
        assert callback_update.callback_query.answers[0]["text"] == "Эта кнопка относится к чужой ссылке."
        assert runtime.active_jobs == {}
        assert len(runtime.pending) == 1

    asyncio.run(scenario())


def test_second_click_on_same_link_is_rejected(tmp_path: Path, sample_url: str) -> None:
    async def scenario() -> None:
        runtime = make_runtime(tmp_path)
        context, _, fake_app = make_context(runtime)

        text_update = make_message_update(sample_url)
        await bot.on_text(text_update, context)  # type: ignore[arg-type]
        callback = text_update.effective_message.replies[0][1]["reply_markup"].inline_keyboard[0][0].callback_data

        first = make_callback_update(callback)
        second = make_callback_update(callback)
        await bot.on_quality(first, context)  # type: ignore[arg-type]
        await bot.on_quality(second, context)  # type: ignore[arg-type]
        await fake_app.drain()

        assert "устарела" in second.callback_query.answers[0]["text"]
        assert runtime.active_jobs == {}

    asyncio.run(scenario())


def test_expired_callback_answer_does_not_block_download(
    tmp_path: Path, sample_url: str
) -> None:
    async def scenario() -> None:
        runtime = make_runtime(tmp_path)
        context, fake_bot, fake_app = make_context(runtime)

        text_update = make_message_update(sample_url)
        await bot.on_text(text_update, context)  # type: ignore[arg-type]
        callback = text_update.effective_message.replies[0][1]["reply_markup"].inline_keyboard[0][0].callback_data
        callback_update = make_callback_update(callback)

        async def too_old(*args: Any, **kwargs: Any) -> None:
            raise BadRequest("Query is too old and response timeout expired")

        callback_update.callback_query.answer = too_old  # type: ignore[method-assign]
        await bot.on_quality(callback_update, context)  # type: ignore[arg-type]
        await fake_app.drain()

        # Даже если Telegram уже не принимает answer, загрузка должна состояться.
        assert len(fake_bot.sent) == 1
        assert runtime.active_jobs == {}
        assert list(runtime.config.work_root.iterdir()) == []

    asyncio.run(scenario())


def test_cooldown_and_active_jobs_limit(tmp_path: Path, sample_url: str) -> None:
    async def scenario() -> None:
        runtime = make_runtime(tmp_path, cooldown=60.0)
        context, fake_bot, fake_app = make_context(runtime)

        first_update = make_message_update(sample_url)
        await bot.on_text(first_update, context)  # type: ignore[arg-type]
        first_cb = first_update.effective_message.replies[0][1]["reply_markup"].inline_keyboard[0][0].callback_data
        await bot.on_quality(make_callback_update(first_cb), context)  # type: ignore[arg-type]
        await fake_app.drain()

        # Вторая ссылка сразу после первой: должна сработать задержка.
        second_update = make_message_update(sample_url)
        await bot.on_text(second_update, context)  # type: ignore[arg-type]
        second_cb = second_update.effective_message.replies[0][1]["reply_markup"].inline_keyboard[0][0].callback_data
        second_click = make_callback_update(second_cb)
        await bot.on_quality(second_click, context)  # type: ignore[arg-type]
        assert "Подожди ещё" in second_click.callback_query.answers[0]["text"]
        assert len(fake_bot.sent) == 1

    asyncio.run(scenario())


def test_text_without_url_gets_hint(tmp_path: Path) -> None:
    async def scenario() -> None:
        runtime = make_runtime(tmp_path)
        context, _, _ = make_context(runtime)
        update = make_message_update("просто привет")
        await bot.on_text(update, context)  # type: ignore[arg-type]
        assert "Пришли ссылку на видео" in update.effective_message.replies[0][0]
        assert runtime.pending == {}

    asyncio.run(scenario())
