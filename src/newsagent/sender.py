"""Отправка в канал: бот (сразу) или Premium-аккаунт Telethon (сразу или отложкой Telegram)."""
from __future__ import annotations

import mimetypes
import os
from datetime import datetime
from pathlib import Path

import httpx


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
        secret = os.environ.get(name, "")
        if secret:
            text = text.replace(secret, "[redacted]")
    return text[:500]


def send_bot(chat: str, photo: Path, caption: str) -> dict:
    """Bot API не умеет отложенные сообщения: бот отправляет только сразу, точную минуту держит очередь outbox."""
    token = os.environ["TELEGRAM_BOT_TOKEN"]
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


def _client():
    from telethon.sessions import StringSession
    from telethon.sync import TelegramClient

    return TelegramClient(
        StringSession(os.environ["TELEGRAM_STRING_SESSION"]),
        int(os.environ["TELEGRAM_API_ID"]),
        os.environ["TELEGRAM_API_HASH"],
    )


def _peer(chat: str):
    raw = chat.strip()
    return int(raw) if raw.lstrip("-").isdigit() else raw


def user_ready() -> bool:
    return all(os.environ.get(name, "").strip() for name in ("TELEGRAM_STRING_SESSION", "TELEGRAM_API_ID", "TELEGRAM_API_HASH"))


def send_user(chat: str, photo: Path, plain: str, entities: list[dict], schedule_at: datetime | None):
    from telethon.tl.types import (
        MessageEntityBlockquote,
        MessageEntityBold,
        MessageEntityCustomEmoji,
        MessageEntityItalic,
    )

    mapping = {
        "bold": MessageEntityBold,
        "italic": MessageEntityItalic,
        "blockquote": MessageEntityBlockquote,
    }
    formatted = []
    for item in entities:
        if item["type"] == "custom_emoji":
            formatted.append(MessageEntityCustomEmoji(item["offset"], item["length"], int(item["custom_emoji_id"])))
        else:
            formatted.append(mapping[item["type"]](item["offset"], item["length"]))
    client = _client()
    client.connect()
    try:
        kwargs = {"caption": plain, "formatting_entities": formatted}
        if schedule_at is not None:
            kwargs["schedule"] = schedule_at
        return client.send_file(_peer(chat), str(photo), **kwargs)
    finally:
        client.disconnect()


def reschedule_user(chat: str, message_id: int, when: datetime) -> None:
    """Переносит уже отложенный пост Telegram на новую минуту (messages.editMessage с schedule_date)."""
    from telethon import functions

    client = _client()
    client.connect()
    try:
        client(functions.messages.EditMessageRequest(peer=_peer(chat), id=int(message_id), schedule_date=when))
    finally:
        client.disconnect()
