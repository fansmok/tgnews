"""Неисправимый брак карточки. Вместо повторной оплаты выбираем другой сюжет."""

from __future__ import annotations

EXTREME_MARKERS = (
    "не футбол",
    "другой вид спорта",
    "не тот вид спорта",
    "пустая картин",
    "пустое фото",
    "нет изображен",
    "нечитаем",
    "сплошной цвет",
    "чужой логотип",
    "логотип сми",
    "логотип медиа",
    "водяной знак сми",
    "нет головы",
    "без головы",
    "лишние конеч",
    "слипшиеся тел",
    "цифры не совпали",
    "чужая инфографика",
    "ошибка на обложке",
    "перепутаны строки",
    "неверный счёт",
    "неверный счет",
    "искажена цитата",
    "обрезан текст",
    "выдуманный факт",
)


def _mentions_house_mark(text: str) -> bool:
    from newsagent.channel import footer

    compact = text.casefold().replace(" ", "").replace(".", "")
    marks = ["gol88", "гол88"]
    house = footer().casefold().replace(" ", "").replace(".", "")
    if house:
        marks.append(house)
    return any(mark in compact for mark in marks)


def extreme_design_issues(issues: list[str]) -> list[str]:
    """Оставляет только брак, из-за которого карточку нельзя публиковать."""
    kept: list[str] = []
    for issue in issues:
        low = issue.casefold()
        extreme = any(marker in low for marker in EXTREME_MARKERS)
        if _mentions_house_mark(low) and not extreme:
            continue
        if extreme:
            kept.append(issue)
    return kept
