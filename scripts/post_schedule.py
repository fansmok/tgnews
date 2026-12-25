#!/usr/bin/env python3
"""Сменить дневную норму основного канала или посмотреть сетку без публикации и запросов к API."""
import argparse
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from newsagent.profiles import automatic_grid
from newsagent.runtime import MSK, profile_id, read_json, write_json


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--posts", type=int, help="обычных новостей в день")
    parser.add_argument("--start", help="открытие, например 10:00")
    parser.add_argument("--end", help="конец дня, например 22:30")
    parser.add_argument("--save", action="store_true", help="записать в shared/channel.json")
    args = parser.parse_args()
    if profile_id() != "football":
        parser.error("Для отдельного профиля настройте windows в его JSON")
    path = ROOT / "shared/channel.json"
    data = read_json(path)
    config = data["grid"].copy()
    for key, value in (("daily_posts", args.posts), ("start", args.start), ("end", args.end)):
        if value is not None:
            config[key] = value
    try:
        automatic_grid(config)
    except ValueError as exc:
        parser.error(str(exc))

    from newsagent import channel
    channel.load()["grid"] = config
    from newsagent.schedule import day_slots

    day = datetime.now(MSK).date()
    slots = day_slots(day, [])
    print(f"{day} · {len(slots)} обычных новостей · МСК · без рекламы")
    print("  ".join(t.strftime("%H:%M") for t, _ in slots))
    if args.save:
        data["grid"] = config
        write_json(path, data)
        print("Сохранено в shared/channel.json. Для Cursor обновите main.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
