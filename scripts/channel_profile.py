#!/usr/bin/env python3
"""Локальная настройка канала. Только --brief обращается к Gemini. Публикации нет."""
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
from newsagent.onboarding import automation_kit, check_files, from_brief, merge_settings  # noqa: E402
from newsagent.telegram_ids import is_private, source_key  # noqa: E402
from newsagent.profiles import source_rows, validate  # noqa: E402
from newsagent.runtime import env_key, memory_dir, profile_id, read_json, write_json  # noqa: E402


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
            "voice": base["voice"],
            "sources": [{"handle": row["handle"], "weight": row.get("weight", 5)}
                        for row in rows if row.get("enabled", True)]}


def sync_editor() -> None:
    """В общий редактор попадают только примеры из поставки, без пользовательских файлов."""
    path = ROOT / "channel-studio.html"
    text = path.read_text(encoding="utf-8")
    presets = {name: template(name) for name in ("football", "epl", "arsenal", "hockey", "basketball")}
    for data in presets.values():
        validate(data, ROOT)
        if any(row["handle"].startswith("-") for row in source_rows(data["sources"])):
            raise ValueError("Замените ID закрытых источников в шаблонах метками private:…")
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
    if args.clone or args.update:
        if not args.name or name == "football":
            raise ValueError("Задайте имя отдельного профиля. Основной football защищён")
        path = ROOT / "profiles" / f"{name}.json"
        if args.clone and path.exists():
            raise ValueError("Профиль уже существует. Для изменений используйте --update --patch")
        if args.update and not args.patch:
            raise ValueError("Для изменений используйте --update --patch")
        data = template(args.clone or name)
        if args.patch:
            data = merge_settings(data, json.load(sys.stdin))
        if args.brief:
            data = from_brief(data, sys.stdin.read(3501).strip())
        check_files(data, ROOT)
        if args.update:
            write_json(ROOT / "tmp" / "profile-backups" / f"{name}.json", read_json(path))
            write_json(path, data)
        else:
            with path.open("x", encoding="utf-8") as file:
                file.write(json.dumps(data, ensure_ascii=False, indent=2) + "\n")
        print("Обновлён" if args.update else "Создан", path.relative_to(ROOT))
    elif args.patch or args.brief:
        raise ValueError("Добавьте --clone ШАБЛОН для создания или --update для адресной правки")
    cfg = channel.load()
    sources = channel.sources()
    styles = ["stadium", *channel.visual().get("references", {})]
    for style in styles:
        channel.check_reference(style)
    print(f'{cfg["name"]} · {cfg["topic"]} · {name}')
    rows = sources["telegram_channels"]
    labels = [("@" + h if not is_private(h) else env_key(source_key(h)) if source_key(h) else "закрытый")
              for h in (s["handle"] for s in rows)]
    print("Источники", ", ".join(labels))
    if args.automation:
        print("Файлы Automation", automation_kit(ROOT, rows).relative_to(ROOT))
    print("Подпись", channel.footer(), "· Референсов", len(styles), "· Реплики", channel.voice().get("mode", "fan"))
    print("Выпусков", channel.grid()["daily_posts"], "· Память", memory_dir(ROOT).relative_to(ROOT))
    print("Переменные", env_key("NEWS_CHANNEL_ID"), env_key("ADS_CHANNEL"))
    if args.text:
        from newsagent.lexicon import classify
        verdict = classify(args.text, "")
        print("Фильтр", "пропустил" if verdict["keep"] else "отклонил — " + verdict["drop_reason"], "· Ранг", verdict["tier"])
    if args.preview:
        from preview_references import preview
        from preview_prompts import save_prompts
        path = ROOT / "tmp" / f"{name}-preview.jpg"
        preview(path)
        print("Локальная проба палитры", path.relative_to(ROOT))
        print("Задания для генерации обложек", save_prompts().relative_to(ROOT))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("name", nargs="?", help="Имя профиля без .json")
    parser.add_argument("--list", action="store_true", help="Все профили")
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--update", action="store_true", help="Обновить именованный профиль с резервной копией")
    action.add_argument("--clone", metavar="ПРОФИЛЬ", help="Создать копию под новым именем")
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--patch", action="store_true", help="Применить JSON из stdin, без ИИ")
    source.add_argument("--brief", action="store_true", help="Создать по тексту из stdin через Gemini")
    parser.add_argument("--automation", action="store_true", help="Собрать инструкции и шаблоны для Cursor")
    parser.add_argument("--text", help="Проверить заголовок на отбор по теме")
    parser.add_argument("--preview", action="store_true", help="Показать палитру и задания для ChatGPT Images и Nano Banana без API")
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
