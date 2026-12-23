#!/usr/bin/env python3
"""Демон канала рекламы: читает расписание, переставляет готовые посты и шлёт очередь бота ровно в минуту."""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from newsagent.ads_watch import current_ads, flush_outbox, sync  # noqa: E402
from newsagent.sender import safe_error  # noqa: E402
from newsagent.runtime import load_dotenv, now_msk  # noqa: E402


def check_ads(gate_on_change: bool) -> bool:
    items, reader = current_ads()
    result = sync(items, reader=reader)
    if not result["changed"]:
        return False
    stamp = now_msk().strftime("%H:%M:%S")
    print(f"[WATCH ADS {stamp}] расписание рекламы изменилось ({reader}): {len(items)} слотов", flush=True)
    for move in result["moves"]:
        print(f"[WATCH ADS {stamp}] {move['status']}: {move['from']} -> {move['to']} ({move['why']}) {move.get('detail') or ''}", flush=True)
    if gate_on_change:
        subprocess.run([str(ROOT / "scripts" / "cron_gate.sh")], cwd=str(ROOT))
    return True


def main() -> int:
    load_dotenv()
    parser = argparse.ArgumentParser()
    parser.add_argument("--interval", type=int, default=20, help="такт очереди бота, секунды")
    parser.add_argument("--ads-every", type=int, default=60, help="как часто читать канал рекламы, секунды")
    parser.add_argument("--gate-on-change", action="store_true", help="после изменения рекламы запустить cron_gate.sh")
    parser.add_argument("--once", action="store_true", help="один проход и выход")
    args = parser.parse_args()

    if not os.environ.get("ADS_CHANNEL", "").strip():
        print("[WATCH ADS] ADS_CHANNEL is missing", file=sys.stderr)
        return 1
    print(f"[WATCH ADS] канал {os.environ['ADS_CHANNEL']}: реклама каждые {args.ads_every}s, очередь каждые {args.interval}s", flush=True)
    last_ads = 0.0
    while True:
        if time.monotonic() - last_ads >= args.ads_every or args.once:
            try:
                check_ads(args.gate_on_change)
            except Exception as exc:  # noqa: BLE001
                print(f"[WATCH ADS] ошибка чтения рекламы: {safe_error(exc)}", file=sys.stderr, flush=True)
            last_ads = time.monotonic()
        try:
            for item in flush_outbox(lead_seconds=args.interval + 5):
                print(f"[WATCH ADS] outbox {item['status']}: {item['publish_at']} {item.get('detail') or ''}", flush=True)
        except Exception as exc:  # noqa: BLE001
            print(f"[WATCH ADS] ошибка очереди: {safe_error(exc)}", file=sys.stderr, flush=True)
        if args.once:
            break
        time.sleep(max(1, args.interval))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
