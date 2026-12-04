#!/usr/bin/env python3
"""Очередь бота: отправить посты, которым пора (ровно в минуту publish_at)."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from newsagent import outbox  # noqa: E402
from newsagent.ads_watch import flush_outbox  # noqa: E402
from newsagent.runtime import load_dotenv  # noqa: E402


def main() -> int:
    load_dotenv()
    parser = argparse.ArgumentParser()
    parser.add_argument("--lead", type=float, default=0, help="сколько секунд можно подождать, чтобы попасть ровно в минуту")
    parser.add_argument("--list", action="store_true")
    args = parser.parse_args()
    if args.list:
        for item in outbox.load():
            print(json.dumps(item, ensure_ascii=False))
        return 0
    results = flush_outbox(args.lead)
    for item in results:
        print(json.dumps({key: item.get(key) for key in ("publish_at", "status", "detail", "run_dir")}, ensure_ascii=False))
    print(f"outbox sent={sum(1 for item in results if item['status'] == 'sent')} failed={sum(1 for item in results if item['status'] != 'sent')}")
    return 0 if all(item["status"] == "sent" for item in results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
