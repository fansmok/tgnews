#!/usr/bin/env python3
"""Создание и проверка канала на этом компьютере, без доступа к Telegram и ИИ."""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from newsagent import channel  # noqa: E402
from newsagent.profiles import validate  # noqa: E402
from newsagent.runtime import env_key, memory_dir, profile_id, read_json  # noqa: E402


def template(name: str) -> dict:
    if not re.fullmatch(r"[a-z][a-z0-9-]{0,39}", name):
        raise ValueError("Некорректное имя шаблона")
    if name != "football":
        return read_json(ROOT / "profiles" / f"{name}.json")
    base = read_json(ROOT / "shared/channel.json")
    rows = read_json(ROOT / base["files"]["sources"])["telegram_channels"]
    colors = read_json(ROOT / base["files"]["brand"])["colors"]
    visual = {k: v for k, v in base["visual"].items() if k != "color_roles"}
    visual.update(primary=colors["green"], panel=colors["panel"], accent=colors["yellow"])
    return {"name": base["name"], "sport": "Футбол", "topic": base["topic"], "visual": visual,
            "sources": [{"handle": row["handle"], "weight": row.get("weight", 5)}
                        for row in rows if row.get("enabled", True)]}


def sync_editor() -> None:
    """В общий редактор попадают только примеры из поставки, без пользовательских файлов."""
    path = ROOT / "channel-studio.html"
    text = path.read_text(encoding="utf-8")
    presets = {name: template(name) for name in ("football", "epl", "arsenal", "hockey", "basketball")}
    for data in presets.values():
        validate(data, ROOT)
    payload = json.dumps(presets, ensure_ascii=False).replace("<", "\\u003c")
    start = '<script type="application/json" id="presets">'
    before, _, rest = text.partition(start)
    _, end, after = rest.partition("</script>")
    if not end:
        raise ValueError("В редакторе нет блока presets")
    path.write_text(before + start + payload + end + after, encoding="utf-8")


def describe(args: argparse.Namespace) -> None:
    if args.name:
        os.environ["TGNEWS_PROFILE"] = args.name
    name = profile_id()
    if args.clone:
        if not args.name or name == "football":
            raise ValueError("Для копии задайте новое имя файла, например my-sport --clone hockey")
        data = template(args.clone)
        validate(data, ROOT)
        path = ROOT / "profiles" / f"{name}.json"
        with path.open("x", encoding="utf-8") as file:
            file.write(json.dumps(data, ensure_ascii=False, indent=2) + "\n")
        print("Создан", path.relative_to(ROOT))
    cfg = channel.load()
    sources = channel.sources()
    styles = ["stadium", *channel.visual().get("references", {})]
    for style in styles:
        channel.check_reference(style)
    print(f'{cfg["name"]} · {cfg["topic"]} · {name}')
    print("Источники", ", ".join("@" + s["handle"] for s in sources["telegram_channels"]))
    print("Подпись", channel.footer(), "· Референсов", len(styles), "· Реплики", channel.voice().get("mode", "fan"))
    print("Выпусков", channel.grid()["daily_posts"], "· Память", memory_dir(ROOT).relative_to(ROOT))
    print("Переменные", env_key("NEWS_CHANNEL_ID"), env_key("ADS_CHANNEL"))
    if args.text:
        from newsagent.lexicon import classify
        verdict = classify(args.text, "")
        print("Фильтр", "пропустил" if verdict["keep"] else "отклонил — " + verdict["drop_reason"], "· Ранг", verdict["tier"])
    if args.preview:
        from preview_references import preview
        path = ROOT / "tmp" / f"{name}-preview.jpg"
        preview(path)
        print("Пример вёрстки", path.relative_to(ROOT))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("name", nargs="?", help="Имя профиля без .json")
    parser.add_argument("--list", action="store_true", help="Все профили")
    parser.add_argument("--clone", metavar="ПРОФИЛЬ", help="Создать копию под новым именем")
    parser.add_argument("--text", help="Проверить заголовок на отбор по теме")
    parser.add_argument("--preview", action="store_true", help="Собрать четыре примера карточек в tmp/")
    parser.add_argument("--sync-editor", action="store_true", help="Обновить встроенные примеры HTML")
    args = parser.parse_args()
    try:
        if args.list:
            print("football", *(p.stem for p in sorted((ROOT / "profiles").glob("*.json"))), sep="\n")
        elif args.sync_editor:
            sync_editor()
        else:
            describe(args)
    except (ValueError, OSError, KeyError, TypeError) as exc:
        print(f"Проверьте профиль. {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
