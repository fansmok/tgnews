#!/usr/bin/env python3
"""Сохранить примеры реальных заданий для двух генераторов на вымышленных сюжетах, без API."""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from newsagent import art  # noqa: E402
from newsagent.channel import load, resolve_reference, topic  # noqa: E402
from newsagent.flux import model_by_id  # noqa: E402
from newsagent.runtime import profile_id  # noqa: E402


def examples():
    mode = load().get("score", "standard")
    yield "news", {"title": "«Север» откроет новую арену осенью"}, {}
    yield "transfer", {"title": "«Север» подписал Артёма Волкова",
                       "paragraphs": ["Игрок перешёл из «Востока» за 12 млн евро."]}, {}
    yield "transfer", {"title": "«Север» ведёт переговоры о переходе Волкова"}, {}
    yield "transfer", {"title": "Клуб опроверг переход капитана"}, {}
    yield "transfer", {"title": "«Восток» арендовал защитника на сезон"}, {}
    yield "contract", {"title": "Капитан продлил контракт на два года"}, {}
    yield "injury", {"title": "Волков пропустит месяц из-за травмы"}, {}
    yield "injury", {"title": "Волков снова тренируется с «Севером»",
                     "paragraphs": ["Форвард восстановился после травмы."]}, {"kind": "poster"}
    yield "news", {"title": "Капитан о победе в дерби",
                   "quote": {"text": "Мы ждали этого весь сезон", "author": "Артём Волков"}}, {}
    yield "fixture", {"title": "«Север» и «Юг» сыграют на новой арене"}, {}
    if mode != "none":
        score = "112:108" if mode == "points" else "3:2"
        yield "result", {"title": f"«Восток» выиграл дерби со счётом {score}"}, {}
    yield "record", {"title": "Волков побил рекорд клуба — 38 очков"}, {}
    for title, subtype, rows in [
        ("Дерби в цифрах", "comparison", [
            "Север | Показатель | Восток", "58% | Владение | 42%", "14 | Удары | 9",
            "6 | В створ | 3", "7 | Угловые | 4", "10 | Фолы | 12",
        ] if load().get("football", True) else [
            "Север | Показатель | Восток", "28 | Броски | 32", "9 | Фолы | 7",
        ]),
        ("Положение команд после трёх туров", "standings", [
            "Команда | И | В | Н | П | Очки", "Север | 3 | 2 | 1 | 0 | 7", "Восток | 3 | 2 | 0 | 1 | 6",
            "Запад | 3 | 1 | 0 | 2 | 3", "Юг | 3 | 0 | 1 | 2 | 1",
        ]),
        ("Цены игроков после переоценки", "market", [
            "Игрок | Стоимость | Изменение", "Волков | 12 млн евро | +2 млн евро", "Морозов | 8 млн евро | −1 млн евро",
        ]),
        ("Пары полуфинала", "bracket", ["Полуфинал", "Север | Запад", "Юг | Восток", "Финал", "— | —"]),
        ("Ход встречи", "timeline", ["12′ | Предупреждение | Морозов", "27′ | Замена | Волков → Орлов"]),
    ]:
        yield "news", {"title": title}, {"kind": "infographic", "news_in_image": True, "subtype": subtype, "facts": rows}


def catalog() -> str:
    lines = [f"# Обложки для канала «{topic()}»", "",
             "Сюжеты вымышлены. На каждую публикацию выбирается одна модель. Первым вложением передайте "
             "указанный референс, вторым — исходное фото или инфографику. Примеры собраны без расхода кредитов.", ""]
    for action, copy, kind in examples():
        story = {"action": action, "title": copy["title"]}
        plan = art.cover_plan(story, copy, kind)
        template = plan["template"]
        size = (1280, 720) if template in {"main", "fixture", "result"} else (800, 1100)
        preferred = art.reference_style(template, plan["badge"], kind, size, copy["title"])
        style, ref = resolve_reference(preferred)
        lines.extend([f"## {plan['badge']} · {plan['headline']}", "", f"Референс — {ref.name}", ""])
        for name in ("ChatGPT Images", "Nano Banana"):
            model = model_by_id(name)
            layout = {"reference_style": style}
            if template == "infographic":
                prompt = art.infographic_prompt(kind, plan["headline"], layout=layout, model=model)
            else:
                prompt = art.build_prompt(story, copy, template, art.card_facts(story, copy), layout=layout,
                                          kind=kind, source_size=size, model=model)
            lines.extend([f"### {name}", "", "~~~text", prompt, "~~~", ""])
    return "\n".join(lines)


def save_prompts() -> Path:
    dest = ROOT / "tmp" / f"{profile_id()}-prompts.md"
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(catalog(), encoding="utf-8")
    return dest


if __name__ == "__main__":
    print(save_prompts().relative_to(ROOT))
