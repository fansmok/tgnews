"""Закрытые новостные каналы. Только чтение через уже авторизованного участника."""
from __future__ import annotations

import io
import re
from datetime import datetime

from newsagent import telegram_user
from newsagent.photos import MAX_BYTES, acceptable
from newsagent.sender import user_ready
from newsagent.telegram_ids import INVITE, is_private, private_tag, source_address

POST_PREFIX = "tgpost://private/"
PHOTO_PREFIX = "tgphoto://private/"


def _channel(client, handle: str):
    address = source_address(handle)
    if match := INVITE.fullmatch(address):
        from telethon import functions, types

        answer = client(functions.messages.CheckChatInviteRequest(match[1]))
        if not isinstance(answer, types.ChatInviteAlready):
            raise PermissionError("Требуется членство в канале")
        entity = answer.chat
    else:
        entity = client.get_entity(telegram_user.resolve_chat(client, address))
        if int(address) != -1_000_000_000_000 - int(entity.id):
            raise PermissionError("Не совпал адрес источника")
    if (not getattr(entity, "broadcast", False) or getattr(entity, "left", False)
            or getattr(entity, "kicked", False) or getattr(entity, "noforwards", False)):
        raise PermissionError("Недоступный канал или запрещено сохранение материалов")
    return entity


def _allowed(message) -> bool:
    return (message is not None and not getattr(message, "fwd_from", None)
            and not getattr(message, "noforwards", False) and not getattr(message, "ttl_period", None))


def _media(message):
    from telethon.tl.types import MessageMediaDocument, MessageMediaPhoto

    media = getattr(message, "media", None)
    if getattr(media, "ttl_seconds", None) or getattr(media, "spoiler", False):
        return None
    if isinstance(media, MessageMediaPhoto):
        return media.photo
    if isinstance(media, MessageMediaDocument):
        document = media.document
        if (getattr(document, "mime_type", "") in {"image/png", "image/jpeg", "image/webp"}
                and 0 < getattr(document, "size", 0) <= MAX_BYTES):
            return document
    return None


def _token(channel_id, anchor, image) -> str:
    # Подмена адреса, правка подписи или замена медиа отзывают исходную привязку.
    return private_tag(f"{channel_id}|{anchor.id}|{anchor.message}|{image.id}|{_media(image).id}")


def _rows(channel_id: int, messages) -> list[dict]:
    groups = {}
    for msg in messages:
        group = getattr(msg, "grouped_id", None)
        groups.setdefault(("album", group) if group else ("post", msg.id), []).append(msg)
    rows = []
    tag = private_tag(str(channel_id))
    for group in groups.values():
        if not all(_allowed(m) for m in group):
            continue
        group.sort(key=lambda m: m.id)
        captions = [m for m in group if (getattr(m, "message", None) or "").strip()]
        if len(captions) != 1:
            continue
        anchor = captions[0]
        if not isinstance(anchor.date, datetime) or not anchor.date.tzinfo:
            continue
        photos = [
            f"{PHOTO_PREFIX}{tag}/{anchor.id}/{m.id}/{_token(channel_id, anchor, m)}"
            for m in group if getattr(_media(m), "id", None)
        ]
        if photos:
            rows.append({"url": f"{POST_PREFIX}{tag}/{anchor.id}", "message_at": anchor.date,
                         "text": anchor.message, "photos": photos, "views": getattr(anchor, "views", 0) or 0})
    return rows


def read_sources(sources: list[dict], limit: int) -> tuple[dict, list[str]]:
    """Один вход на все закрытые ленты. Ошибка одной ленты не отменяет остальные."""
    if not sources:
        return {}, []
    if not user_ready():
        return {}, [f"{s['id']}: session_missing" for s in sources]
    try:
        client = telegram_user.connect_user()
    except Exception as exc:
        return {}, [f"{s['id']}: {type(exc).__name__}" for s in sources]
    posts, errors, seen = {}, [], set()
    try:
        for source in sources:
            key = source["id"]
            try:
                entity = _channel(client, source["handle"])
                if entity.id in seen:
                    errors.append(f"{key}: duplicate_channel")
                    continue
                seen.add(entity.id)
                posts[key] = _rows(entity.id, client.iter_messages(entity, limit=min(120, limit)))
            except Exception as exc:
                errors.append(f"{key}: {type(exc).__name__}")
    finally:
        client.disconnect()
    return posts, errors


class _LimitedImage(io.BytesIO):
    def write(self, data):
        if self.tell() + len(data) > MAX_BYTES:
            raise ValueError("photo too large")
        return super().write(data)


def read_photo(story: dict, sources: list[dict]) -> tuple[str, bytes] | None:
    """Заново проверяем доступ и принадлежность картинки посту до передачи в Vision."""
    if not user_ready():
        return None
    source = next((s for s in sources if s.get("id") == story.get("source_id") and s.get("enabled", True)
                   and is_private(s.get("handle", ""))), None)
    if not source:
        return None
    client = telegram_user.connect_user()
    try:
        entity = _channel(client, source["handle"])
        tag = private_tag(str(entity.id))
        match = re.fullmatch(POST_PREFIX + tag + r"/([1-9]\d{0,9})", str(story.get("url")))
        if not match:
            return None
        anchor_id = int(match[1])
        prefix = f"{PHOTO_PREFIX}{tag}/{anchor_id}/"
        tokens = {}
        for value in (story.get("image_urls") or [])[:10]:
            ref = re.fullmatch(prefix + r"([1-9]\d{0,9})/([a-f0-9]{20})", value)
            if ref:
                tokens[int(ref[1])] = ref[2]
        if not tokens:
            return None
        messages = client.get_messages(entity, ids=list(dict.fromkeys([anchor_id, *tokens])))
        by_id = {m.id: m for m in messages if _allowed(m)}
        anchor = by_id.get(anchor_id)
        if not anchor or not getattr(anchor, "message", None):
            return None
        for mid, token in tokens.items():
            msg = by_id.get(mid)
            if not msg or not getattr(_media(msg), "id", None):
                continue
            group = getattr(anchor, "grouped_id", None)
            if mid != anchor_id and (not group or group != getattr(msg, "grouped_id", None)):
                continue
            if _token(entity.id, anchor, msg) != token:
                continue
            ref = prefix + f"{mid}/{token}"
            buffer = _LimitedImage()
            try:
                client.download_media(msg, file=buffer)
            except ValueError:
                continue
            data = buffer.getvalue()
            if acceptable(ref, data)[0]:
                return ref, data
        return None
    finally:
        client.disconnect()
