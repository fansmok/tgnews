"""Отправка в канал: бот (сразу) или Premium-аккаунт Telethon (сразу или отложкой Telegram)."""
from __future__ import annotations

import mimetypes
from datetime import datetime
from pathlib import Path

import httpx

from newsagent.runtime import channel_env


def mime_of(path: Path) -> str:
    guessed, _ = mimetypes.guess_type(path.name)
    return guessed or "application/octet-stream"


def safe_error(exc: Exception) -> str:
    if isinstance(exc, httpx.HTTPStatusError):
        return f"Telegram HTTP {exc.response.status_code}"
    if isinstance(exc, httpx.RequestError):
        return f"Telegram request failed: {exc.__class__.__name__}"
    text = str(exc)
    for name in ("TELEGRAM_BOT_TOKEN", "TELEGRAM_STRING_SESSION", "TELEGRAM_API_HASH"):
        secret = channel_env(name)
        if secret:
            text = text.replace(secret, "[redacted]")
    return text[:500]


def send_bot(chat: str, photo: Path, caption: str) -> dict:
    """Bot API не умеет отложенные сообщения: бот отправляет только сразу, точную минуту держит очередь outbox."""
    token = channel_env("TELEGRAM_BOT_TOKEN")
    data = {"chat_id": chat, "caption": caption, "parse_mode": "HTML"}
    with photo.open("rb") as handle:
        response = httpx.post(
            f"https://api.telegram.org/bot{token}/sendPhoto",
            data=data,
            files={"photo": (photo.name, handle, mime_of(photo))},
            timeout=60,
        )
    response.raise_for_status()
    payload = response.json()
    if not payload.get("ok"):
        raise RuntimeError(payload.get("description") or "sendPhoto failed")
    return payload["result"]


def user_ready() -> bool:
    return all(channel_env(name).strip() for name in ("TELEGRAM_STRING_SESSION", "TELEGRAM_API_ID", "TELEGRAM_API_HASH"))


def send_user(chat: str, photo: Path, plain: str, entities: list[dict], schedule_at: datetime | None):
    from newsagent.telegram_user import send_photo
    return send_photo(chat, str(photo), plain, entities, schedule_at)


def reschedule_user(chat: str, message_id: int, when: datetime) -> None:
    """Переносит уже отложенный пост Telegram на новую минуту (messages.editMessage с schedule_date)."""
    from newsagent.telegram_user import reschedule_message

    reschedule_message(chat, message_id, when)
