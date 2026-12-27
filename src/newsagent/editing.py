"""Структура одной новости. Здесь нет запросов к моделям или сетевым сервисам."""
from __future__ import annotations

import re

from newsagent.caption import contains_ad
from newsagent.copytext import RANK_MARK

_RANK_TOPIC = re.compile(
    r"рейтинг|топ\b|топ[- ]?\d|самы[ехми]|лучши|лидер|посещаем|бомбардир|результативн|"
    r"статистик|стоимост|тройк|пят[её]рк|перв[аы]\w* мест", re.I,
)
_NUMBER = r"\d+(?:[ \u00a0\u202f]\d{3}\b)*(?:[.,]\d+)?"
_MEASURE = re.compile(
    _NUMBER + r"\s*(?:(?:млн|млрд|тыс)\.?\s*)?(?:зрител\w*|болельщик\w*|человек\w*|гол(?:а|ов)?\b|"
    r"мяч\w*|очк\w*|передач\w*|евро|руб\w*|доллар\w*|фунт\w*|балл\w*|%|[€$£₽])", re.I,
)
_DIMENSIONS = {
    "росте": (r"рост(?:а|е|ом|у)?|выше|ниже|высот\w*", r"см|сантиметр\w*"),
    "возрасте": (r"возраст\w*|старше|младше", r"лет|год[а]?"),
    "весе": (r"вес\w*|тяжелее|легче", r"кг|килограмм\w*"),
    "очках": (r"очк\w*|балл\w*", r"очк\w*|балл\w*"),
    "времени": (r"врем\w*|быстрее|медленнее|отста\w*|оперед\w*", r"секунд\w*|минут\w*"),
}
_COMPARISON = re.compile(r"\bразница\s+в\s+(" + "|".join(_DIMENSIONS) + r")\b", re.I)
_RECORD = re.compile(r"\bрекорд(?:[ауыое]|ом|ами|ов|ах|н\w*)?\b", re.I)
_BAD_VERB = re.compile(
    r"\b(?:обнови\w*|побил\w*)\s+(?:\w+\s+){0,2}(?:рубеж|порог|планку)\b|"
    r"\b(?:преодолел\w*|перешагнул\w*)\s+(?:\w+\s+){0,2}рекорд\b", re.I,
)


def ranked_rows(text: str) -> list[str]:
    """Только цельная последовательность измеримых результатов. Не даты, опрос или дайджест."""
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    start = next((i for i, line in enumerate(lines) if RANK_MARK.match(line)), len(lines))
    lead, rows = " ".join(lines[:start]), lines[start:]
    if (not 2 <= len(rows) <= 10 or not lead or "?" in lead
            or re.search(r"дайджест|подборка новост|новости (?:дня|утра|вечера|недели)", lead, re.I)):
        return []
    result = []
    for pos, line in enumerate(rows, 1):
        mark = RANK_MARK.match(line)
        if not mark or int(mark[1]) != pos:
            return []
        body = line[mark.end():]
        if not re.search(r"\d", body) or not re.search(r"[а-яёa-z]", body, re.I):
            return []
        result.append(body)
    if not _RANK_TOPIC.search(lead):
        return []
    return result


def short_ranking(text: str) -> list[str]:
    rows = ranked_rows(text)
    if len(rows) > 6 or sum(map(len, rows)) > 680 or any(len(row) > 310 for row in rows):
        return []
    return rows


def row_highlight(row: str) -> str:
    measure = _MEASURE.search(row)
    if measure:
        return measure[0].strip()
    return re.findall(_NUMBER, row)[-1]


def keep_comparison(source: str) -> dict | None:
    """В короткой сцене с пояснением сохраняем исходную подводку и предмет сравнения."""
    if len(source) > 320 or contains_ad(source) or re.search(r"[@#|<>!?*]|подпиш|голосуй|читайте", source, re.I):
        return None
    parts = re.split(r"(?:\s+[—–-]\s+|\n+|(?<=[.])\s+)(?=разница\s+в\s+)", source, maxsplit=1, flags=re.I)
    if len(parts) != 2:
        return None
    lead, fact = (part.strip() for part in parts)
    if not 20 <= len(lead) <= 120 or lead.isupper() or "\n" in lead or "\n" in fact:
        return None
    comparison = _COMPARISON.match(fact)
    if not comparison:
        return None
    _, units = _DIMENSIONS[comparison[1].casefold()]
    size = re.search(_NUMBER + rf"\s*(?:{units})\b", fact, re.I)
    if not size:
        return None
    return {"title": lead, "paragraphs": [fact[:1].upper() + fact[1:]], "bold_spans": [size[0]],
            "quote": None, "source_text": source, "engine": "source_comparison"}


def keep_ranking(source: str) -> dict | None:
    """В готовом коротком рейтинге не просим модель заново распределять числа по матчам."""
    rows = short_ranking(source)
    if not rows:
        return None
    lead = source.splitlines()[0].strip().rstrip(":")
    if len(source.splitlines()) != len(rows) + 1 or len(lead) > 120 or lead.isupper():
        return None
    # Убираем спонсора только из названия турнира. Рекламные предложения не чистим для публикации.
    clean = [re.sub(r"\b(?:фонбет|fonbet|winline|betboom)\s+(?=кубк|кубок|лиги?\b)", "", row, flags=re.I)
             for row in rows]
    text = "\n".join([lead, *clean])
    if contains_ad(text) or re.search(r"[@#|<>!?*]|подпиш|голосуй|читайте|источник\s*:", text, re.I):
        return None
    return {"title": lead, "paragraphs": [f"{i}) {row}" for i, row in enumerate(clean, 1)],
            "bold_spans": list(dict.fromkeys(row_highlight(row) for row in clean)),
            "quote": None, "source_text": source[:4000], "engine": "source_ranking"}


def _numbers(row: str) -> list[str]:
    return [re.sub(r"\s", "", n).replace(",", ".") for n in re.findall(_NUMBER, row)]


def caption_board(story: dict) -> dict | None:
    """Если источник дал обычное фото и готовый рейтинг, рисуем его из строк самого поста."""
    if story.get("source_kind") != "telegram":
        return None
    draft = keep_ranking(story.get("post_text") or "")
    if not draft:
        return None
    rows = draft["paragraphs"]
    if sum(map(len, rows)) > 420 or any(len(row) > 125 for row in rows):
        return None
    # Две колонки. Вся фраза с датой, соперниками и значением остаётся в одной ячейке.
    facts = [row.replace(") ", " | ", 1) for row in rows]
    return {"kind": "infographic", "subtype": "ranking", "board_from_source": True, "board_origin": "caption",
            "language": "ru", "facts": facts, "numbers": [n for row in facts for n in _numbers(row)],
            "data_complete": True, "texts": []}


def ranking_issue(rows: list[str], paragraphs: list[str]) -> str:
    if len(rows) != len(paragraphs):
        return f"Сохрани все {len(rows)} места исходного рейтинга, по одному пронумерованному абзацу на место."
    for pos, (original, paragraph) in enumerate(zip(rows, paragraphs), 1):
        mark = RANK_MARK.match(paragraph)
        if not mark or int(mark[1]) != pos:
            return f"Верни номер {pos}) в начало отдельной строки рейтинга."
        body = paragraph[mark.end():]
        if _numbers(body) != _numbers(original):
            return f"Верни в строку {pos} её значения, даты и порядок чисел из источника."
        # Названия в кавычках позволяют отличить соседние пары даже при равных значениях.
        clubs = re.findall(r"«([^»]+)»", original.casefold())
        if any(name not in body.casefold() for name in clubs):
            return f"Сверь участников строки {pos} с источником."
    return ""


def wording_issue(source: str, text: str) -> str:
    if _BAD_VERB.search(text):
        return "Неверное сочетание глагола и показателя. Назови конкретный результат и период обычными словами."
    if _RECORD.search(text) and not re.search(
        r"\bрекорд|\brecord\b|впервые в истории|за всю историю|никогда (?:ранее|ещ[её])|"
        r"ни (?:одна|один|разу)|лучши\w+ (?:старт|результат|показатель) в истории", source, re.I,
    ):
        return "Источник не подтверждает рекорд. Дай точную цифру, период и масштаб сравнения без усиления."
    if comparison := _COMPARISON.search(source):
        name, units = _DIMENSIONS[comparison[1].casefold()]
        measure = re.compile(rf"({_NUMBER})\s*(?:{units})\b", re.I)
        size = measure.search(source[comparison.end():].split("\n")[0])
        if size and (not re.search(rf"\b(?:{name})\b", text, re.I) or size[1] not in measure.findall(text)):
            return f"Сохрани предмет сравнения (разница в {comparison[1]}), участников, число и единицу."
    if _RECORD.search(text) and _MEASURE.search(source) and not _MEASURE.search(text):
        return "Укажи само значение рекорда с единицей измерения. Одного периода или номера тура недостаточно."
    return ""
