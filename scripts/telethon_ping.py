#!/usr/bin/env python3
"""Проверка сессии Telegram и прав доступа без отправки сообщений."""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from newsagent.runtime import channel_env, env_key, load_dotenv  # noqa: E402


def access_check(client) -> int:
    """Не выводим названия, адреса, приглашения или содержимое закрытых каналов."""
    from newsagent.channel import sources
    from newsagent.private_news import _channel
    from newsagent.telegram_ids import is_private
    from newsagent.telegram_user import resolve_chat
    from telethon import functions

    errors = 0
    seen = set()
    for key in ("NEWS_CHANNEL_ID", "ADS_CHANNEL"):
        label = env_key(key)
        try:
            chat = channel_env(key)
            if not chat:
                raise ValueError("missing")
            peer = resolve_chat(client, chat)
            entity = client.get_entity(peer)
            if not getattr(entity, "broadcast", False) or getattr(entity, "left", False):
                raise PermissionError()
            client.get_messages(peer, limit=1)
            if key == "NEWS_CHANNEL_ID":
                rights = getattr(entity, "admin_rights", None)
                if not (getattr(entity, "creator", False) or getattr(rights, "post_messages", False)):
                    print(f"ERROR {label} требуется право публикации")
                    errors += 1
                    continue
                client(functions.messages.GetScheduledHistoryRequest(peer=peer, hash=0))
            if entity.id in seen:
                print("ERROR один канал указан для новостей и расписания рекламы")
                errors += 1
            seen.add(entity.id)
            print(f"OK {label} доступ подтверждён")
        except Exception as exc:
            print(f"ERROR {label} проверьте адрес и права ({type(exc).__name__})")
            errors += 1
    for index, source in enumerate(sources()["telegram_channels"], 1):
        if not source.get("enabled", True) or not is_private(source["handle"]):
            continue
        try:
            entity = _channel(client, source["handle"])
            client.get_messages(entity, limit=1)
            if entity.id in seen:
                print(f"ERROR источник {index} дублирует другой канал")
                errors += 1
                continue
            seen.add(entity.id)
            print(f"OK закрытый источник {index} доступен")
        except Exception as exc:
            print(f"ERROR источник {index} проверьте доступ и защиту контента ({type(exc).__name__})")
            errors += 1
    return int(bool(errors))


def main() -> int:
    load_dotenv()
    parser = argparse.ArgumentParser()
    parser.add_argument("--access", action="store_true", help="Проверить доступ к каналам")
    args = parser.parse_args()
    for key in ("TELEGRAM_API_ID", "TELEGRAM_API_HASH", "TELEGRAM_STRING_SESSION"):
        if not channel_env(key):
            print(f"ERROR missing {env_key(key)}")
            return 1
    from newsagent.telegram_user import connect_user

    try:
        client = connect_user()
        try:
            me = client.get_me()
            if args.access:
                return access_check(client)
            print(f"OK telethon premium={bool(me.premium)}")
            return 0
        finally:
            client.disconnect()
    except Exception as exc:
        print(f"ERROR telethon {type(exc).__name__}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
