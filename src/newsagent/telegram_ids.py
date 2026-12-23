"""Входные адреса Telegram. Приватная ссылка на пост указывает канал, не даёт доступа."""
from __future__ import annotations

import hashlib
import re

from newsagent.runtime import channel_env, env_key

_ALIAS = re.compile(r"private:([a-z][a-z0-9_]{0,31})", re.I)
_POST = re.compile(r"(?:https?://)?t\.me/c/([1-9]\d{0,11})(?:/[1-9]\d*){0,2}/?(?:\?[^\s#]*)?", re.I)
_PUBLIC = re.compile(r"(?:@|(?:https?://)?t\.me/(?:s/)?)?([a-z][a-z0-9_]{3,31})/?", re.I)
INVITE = re.compile(r"(?:https?://)?t\.me/(?:\+|joinchat/)([A-Za-z0-9_-]{8,128})/?", re.I)


def private_id(value: str) -> str:
    raw = value.strip()
    if match := _POST.fullmatch(raw):
        # PeerChannel в Telethon и chat.id в Bot API кодируются одинаково.
        return str(-1_000_000_000_000 - int(match[1]))
    if re.fullmatch(r"-1\d{12}", raw) and int(raw) < -1_000_000_000_000:
        return raw
    return ""


def chat_address(raw: str) -> str:
    """Нормализуем назначения и рекламные каналы до передачи Bot API и MTProto."""
    if not raw:
        return ""
    if target := private_id(raw):
        return target
    if match := _PUBLIC.fullmatch(raw):
        return "@" + match[1] if "/" in raw else raw
    if raw.lstrip("-").isdigit() or "t.me/" in raw.lower() or raw.startswith(("http:", "https:", "+")):
        raise ValueError("Для канала укажите @имя, Telegram ID или ссылку t.me/c/… на пост")
    return raw


def source_handle(raw: str) -> str:
    if target := private_id(raw):
        return target
    if _ALIAS.fullmatch(raw):
        return raw.lower()
    if match := _PUBLIC.fullmatch(raw):
        return match[1].lower()
    raise ValueError("Нужны @имя, ID канала -100…, t.me/c/… или private:метка. Приглашения храните в секретах")


def is_private(handle: str) -> bool:
    return handle.startswith(("private:", "-"))


def source_key(handle: str) -> str:
    alias = _ALIAS.fullmatch(handle)
    return "TG_SOURCE_" + alias[1].upper() if alias else ""


def source_address(handle: str) -> str:
    key = source_key(handle)
    if key:
        raw = channel_env(key)
        if INVITE.fullmatch(raw):
            return raw
        if not private_id(raw):
            raise ValueError(f"В {env_key(key)} укажите ID, приватную ссылку на пост или действующее приглашение")
        return private_id(raw)
    if target := private_id(handle):
        return target
    raise ValueError("Неверный адрес закрытого источника")


def private_tag(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()[:20]
