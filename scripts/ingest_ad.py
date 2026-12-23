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
from newsagent.channels import remember_updates  # noqa: E402
from newsagent.runtime import iso, load_dotenv, now_msk  # noqa: E402


def main() -> int:
    load_dotenv()
    raw = sys.stdin.read().strip()
    payload = payload_from_body(raw)
    if payload is None:
        print("skipped=empty")
        return 0
    item = message_from_webhook(payload, now_msk())
    if not item:
        print("skipped=no_text")
        return 0
    post = payload.get("channel_post") or payload.get("edited_channel_post") or payload.get("message") or {}
    message_id = payload.get("message_id") or (post.get("message_id") if isinstance(post, dict) else None)
    remember_updates([{**item, "message_id": message_id}])
    print(f"ingested message_at={iso(item['message_at'])}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
