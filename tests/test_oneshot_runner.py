"""Проверка настоящего Application в одноразовом режиме (без сети)."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from telegram import Bot, User

import bot

USER_ID = 4242


def test_run_once_through_real_application(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    sent: list[dict[str, Any]] = []

    async def fake_initialize(self: Bot, *args: object, **kwargs: object) -> None:
        # Настоящий initialize ходит в Telegram за getMe; здесь подставляем
        # пользователя-бота, чтобы CommandHandler смог разобрать /id.
        self._bot_user = User(  # type: ignore[attr-defined]
            id=123456, is_bot=True, first_name="Test", username="test_bot"
        )

    async def fake_shutdown(self: Bot, *args: object, **kwargs: object) -> None:
        return None

    async def fake_send_message(self: Bot, *args: object, **kwargs: Any) -> Any:
        sent.append(kwargs)
        return SimpleNamespace(message_id=1)

    monkeypatch.setattr(Bot, "initialize", fake_initialize)
    monkeypatch.setattr(Bot, "shutdown", fake_shutdown)
    monkeypatch.setattr(Bot, "send_message", fake_send_message)

    config = bot.Config(
        token="123456:TESTTOKEN",
        allowed_user_ids=frozenset({USER_ID}),
        proxy=None,
        cookies_file=None,
        cookies_temp_path=None,
        work_root=tmp_path / "work",
        max_concurrent=1,
        cooldown_seconds=0.0,
        max_jobs_per_user=1,
        max_runtime_seconds=0,
        oneshot=True,
    )
    raw_update = {
        "update_id": 1,
        "message": {
            "message_id": 5,
            "date": 0,
            "chat": {"id": USER_ID, "type": "private"},
            "from": {"id": USER_ID, "is_bot": False, "first_name": "Test"},
            "text": "/id",
            "entities": [{"type": "bot_command", "offset": 0, "length": 3}],
        },
    }

    assert bot.run_once(config, raw_update) == 0
    assert len(sent) == 1
    assert sent[0]["chat_id"] == USER_ID
    assert str(USER_ID) in sent[0]["text"]


def test_oneshot_url_then_callback_end_to_end(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, sample_url: str
) -> None:
    """URL-сообщение и нажатие кнопки — два отдельных одноразовых запуска."""

    sent: list[dict[str, Any]] = []
    answers: list[dict[str, Any]] = []
    edits: list[dict[str, Any]] = []
    videos: list[dict[str, Any]] = []
    downloads: list[dict[str, Any]] = []
    job_dir = tmp_path / "work" / "job-1"

    async def fake_initialize(self: Bot, *args: object, **kwargs: object) -> None:
        self._bot_user = User(  # type: ignore[attr-defined]
            id=123456, is_bot=True, first_name="Test", username="test_bot"
        )

    async def fake_shutdown(self: Bot, *args: object, **kwargs: object) -> None:
        return None

    async def fake_send_message(self: Bot, *args: object, **kwargs: Any) -> Any:
        sent.append(kwargs)
        return SimpleNamespace(message_id=100)

    async def fake_answer_callback(self: Bot, *args: object, **kwargs: Any) -> Any:
        answers.append(kwargs)
        return True

    async def fake_edit_message_text(self: Bot, *args: object, **kwargs: Any) -> Any:
        edits.append(kwargs)
        return True

    async def fake_send_video(self: Bot, *args: object, **kwargs: Any) -> Any:
        videos.append(kwargs)
        return SimpleNamespace(message_id=101)

    def fake_download_media(url: str, **kwargs: Any) -> bot.DownloadResult:
        downloads.append({"url": url, **kwargs})
        job_dir.mkdir(parents=True, exist_ok=True)
        file_path = job_dir / "video.mp4"
        file_path.write_bytes(b"fake video bytes")
        return bot.DownloadResult(
            path=file_path,
            title="Sample video",
            kind="video",
            duration=3,
            width=640,
            height=360,
            size=16,
            max_height=kwargs["max_height"],
            extractor="test",
            webpage_url=url,
        )

    monkeypatch.setattr(Bot, "initialize", fake_initialize)
    monkeypatch.setattr(Bot, "shutdown", fake_shutdown)
    monkeypatch.setattr(Bot, "send_message", fake_send_message)
    monkeypatch.setattr(Bot, "answer_callback_query", fake_answer_callback)
    monkeypatch.setattr(Bot, "edit_message_text", fake_edit_message_text)
    monkeypatch.setattr(Bot, "send_video", fake_send_video)
    monkeypatch.setattr(bot, "download_media", fake_download_media)

    work_root = tmp_path / "work"
    work_root.mkdir(parents=True, exist_ok=True)
    config = bot.Config(
        token="123456:TESTTOKEN",
        allowed_user_ids=frozenset({USER_ID}),
        proxy=None,
        cookies_file=None,
        cookies_temp_path=None,
        work_root=work_root,
        max_concurrent=1,
        cooldown_seconds=0.0,
        max_jobs_per_user=1,
        max_runtime_seconds=0,
        oneshot=True,
    )

    # Запуск №1: пользователь прислал ссылку.
    message_update = {
        "update_id": 1,
        "message": {
            "message_id": 5,
            "date": 0,
            "chat": {"id": USER_ID, "type": "private"},
            "from": {"id": USER_ID, "is_bot": False, "first_name": "Test"},
            "text": f"Смотри: {sample_url}",
        },
    }
    assert bot.run_once(config, message_update) == 0
    assert len(sent) == 1
    prompt_text = sent[0]["text"]
    assert sample_url in prompt_text
    markup = sent[0]["reply_markup"]
    callback_data = markup.inline_keyboard[0][0].callback_data
    assert callback_data.startswith("dl:")

    # Запуск №2: новый процесс, пришло только нажатие кнопки.
    callback_update = {
        "update_id": 2,
        "callback_query": {
            "id": "cb-1",
            "chat_instance": "test-instance",
            "from": {"id": USER_ID, "is_bot": False, "first_name": "Test"},
            "data": callback_data,
            "message": {
                "message_id": 100,
                "date": 0,
                "chat": {"id": USER_ID, "type": "private"},
                "from": {
                    "id": 123456,
                    "is_bot": True,
                    "first_name": "Test",
                    "username": "test_bot",
                },
                "text": prompt_text,
            },
        },
    }
    assert bot.run_once(config, callback_update) == 0

    assert len(downloads) == 1
    assert downloads[0]["url"] == sample_url
    assert len(videos) == 1
    assert videos[0]["chat_id"] == USER_ID
    assert not job_dir.exists()
    assert len(answers) == 1
    assert any("Готово" in str(edit.get("text", "")) for edit in edits)


def test_main_requires_update_json(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123456:TESTTOKEN")
    monkeypatch.setenv("DOWNLOAD_DIR", str(tmp_path))
    monkeypatch.delenv("TELEGRAM_UPDATE_JSON", raising=False)

    assert bot.main(["--once"]) == 2
    assert list((tmp_path).rglob("run-*")) == []


def test_main_rejects_unknown_arguments() -> None:
    assert bot.main(["--unknown"]) == 2
    assert bot.main(["--once", "--poll"]) == 2
