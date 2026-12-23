#!/usr/bin/env python3
"""Кладёт текст поста из канала рекламы в memory/ads-inbox.json.

Тело — сам текст, как его написали. Время в строках московское.
JSON с полем text тоже принимается. День поста — сегодня по Москве,
если в тексте нет «завтра» или даты.
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from newsagent.ads import message_from_webhook, payload_from_body  # noqa: E402
from newsagent.channels import remember_updates, same_channel  # noqa: E402
from newsagent.runtime import channel_env, iso, load_dotenv, now_msk, profile_id  # noqa: E402


def accept_payload(payload: dict) -> bool:
    """Чужой wake или рекламный пост не должен ни выбрать профиль, ни запустить его выпуск."""
    if "profile" in payload and payload["profile"] != profile_id():
        return False
    if payload.get("source") == "wake" and "profile" not in payload:
        return profile_id() == "football"
    post = payload.get("channel_post") or payload.get("edited_channel_post") or payload.get("message") or payload
    if not isinstance(post, dict):
        return False
    chat = post.get("chat") or payload.get("chat")
    if chat is not None:
        return isinstance(chat, dict) and same_channel(chat, channel_env("ADS_CHANNEL"))
    if "chat_id" in payload:
        return same_channel({"id": payload["chat_id"], "username": payload.get("chat_username")}, channel_env("ADS_CHANNEL"))
    if profile_id() != "football" and "profile" not in payload:
        return False
    return True


def store_ad(payload: dict) -> dict | None:
    if payload.get("source") in {"wake", "manual", "gate"} or not accept_payload(payload):
        return None
    if isinstance(payload.get("context"), str) and not payload.get("text"):
        payload = {**payload, "text": payload["context"]}
    item = message_from_webhook(payload, now_msk())
    if not item:
        return None
    post = payload.get("channel_post") or payload.get("edited_channel_post") or payload.get("message") or {}
    message_id = payload.get("message_id") or (post.get("message_id") if isinstance(post, dict) else None)
    remember_updates([{**item, "message_id": message_id}])
    return item


def main() -> int:
    load_dotenv()
    payload = payload_from_body(sys.stdin.read().strip())
    if not payload:
        print("skipped=empty")
    elif not accept_payload(payload):
        print("skipped=foreign_event")
        return 2
    elif item := store_ad(payload):
        print(f"ingested message_at={iso(item['message_at'])}")
    else:
        print("skipped=no_text")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
