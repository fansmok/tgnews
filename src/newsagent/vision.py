"""Что на картинке новости: обычное фото или инфографика, где новость целиком в изображении."""
from __future__ import annotations

import io
import re
from collections import Counter
from pathlib import Path

from PIL import Image

from newsagent.gemini import GeminiUnavailable, generate_json, image_part

INFO_CUES = re.compile(
    r"таблиц|статистик|в цифрах|цифры|рейтинг|топ-?\s?\d|лучши[ехм]|самы[ехм]|претендент|номинант|шорт-?лист|"
    r"символическ|сборная (?:тура|сезона|года)|\bxg\b|расклад|сетк[аи]|жеребь[её]вк|итоги|рекорд|бомбардир|"
    r"ассистент|стоимост|кто (?:лучше|больше)|сравнени|инфографик|список|голосова|бюллетен",
    re.IGNORECASE,
)
# Эти слова значат, что новость нарисована на картинке. «Стоимость» и «рекорд» сами по себе — текст про игрока.
STRUCTURAL_CUES = re.compile(
    r"таблиц|рейтинг|топ-?\s?\d|претендент|номинант|шорт-?лист|символическ|"
    r"сетк[аи]|жеребь[её]вк|инфографик|список|календар",
    re.IGNORECASE,
)
SUBTYPE_LABEL = {
    "standings": "ТАБЛИЦА",
    "stats": "СТАТИСТИКА",
    "ranking": "ТОП",
    "nominees": "ПРЕТЕНДЕНТЫ",
    "lineup": "СОСТАВ",
    "fixtures": "КАЛЕНДАРЬ",
    "results": "РЕЗУЛЬТАТЫ",
    "draw": "ЖЕРЕБЬЁВКА",
    "comparison": "СРАВНЕНИЕ",
}
DEFAULT_LABEL = "ИНФОГРАФИКА"
SCHEMA = {
    "type": "OBJECT",
    "properties": {
        "kind": {"type": "STRING", "enum": ["photo", "infographic", "poster", "screenshot", "other"]},
        "news_in_image": {"type": "BOOLEAN"},
        "subtype": {
            "type": "STRING",
            "enum": ["standings", "stats", "ranking", "nominees", "lineup", "fixtures", "results", "draw", "comparison", "quote", "other"],
        },
        "language": {"type": "STRING"},
        "summary_ru": {"type": "STRING"},
        "facts": {"type": "ARRAY", "items": {"type": "STRING"}},
        "texts": {
            "type": "ARRAY",
            "items": {
                "type": "OBJECT",
                "properties": {"src": {"type": "STRING"}, "ru": {"type": "STRING"}},
                "required": ["src", "ru"],
            },
        },
        "numbers": {"type": "ARRAY", "items": {"type": "STRING"}},
        "watermark": {"type": "STRING", "enum": ["top", "bottom", "none"]},
        "watermark_share": {"type": "NUMBER"},
    },
    "required": ["kind", "news_in_image", "subtype", "language", "summary_ru", "facts", "texts", "numbers", "watermark", "watermark_share"],
}
NUMBERS_SCHEMA = {
    "type": "OBJECT",
    "properties": {"numbers": {"type": "ARRAY", "items": {"type": "STRING"}}},
    "required": ["numbers"],
}


def _jpeg(path: Path, side: int = 1280) -> bytes:
    with Image.open(path) as image:
        rgb = image.convert("RGB")
        rgb.thumbnail((side, side), Image.Resampling.LANCZOS)
        buffer = io.BytesIO()
        rgb.save(buffer, format="JPEG", quality=90)
        return buffer.getvalue()


def graphic_ratio(image: Image.Image) -> float:
    """Доля пикселей в шести самых частых цветах. У фото она низкая, у плоской графики и таблиц — высокая."""
    small = image.convert("RGB").resize((96, 96), Image.Resampling.BILINEAR)
    quantized = [(r >> 4, g >> 4, b >> 4) for r, g, b in small.getdata()]
    top = Counter(quantized).most_common(6)
    return sum(count for _color, count in top) / len(quantized)


def heuristic(story: dict, path: Path) -> dict:
    text = f"{story.get('title') or ''}\n{story.get('summary') or ''}"
    with Image.open(path) as image:
        ratio = graphic_ratio(image)
    from newsagent.copytext import BOARD_CAPTION

    cue = bool(INFO_CUES.search(text))
    structural = bool(STRUCTURAL_CUES.search(text))
    # Любая доска с несколькими строками: таблица, рейтинг, список сумм, гонка бомбардиров.
    # Один рекорд на портрете сюда не входит.
    market_board = bool(BOARD_CAPTION.search(text))
    short = bool(story.get("short_post")) or len(text) <= 260
    flat = short and ratio >= 0.35
    # Брендированные фото-карточки СМИ тоже «плоские», поэтому одного цвета мало: нужна подпись-подсказка.
    # «Рекорд» и «стоимость» не делают портрет таблицей: рамка только у настоящей графики.
    # Список рыночных стоимостей плоский чуть слабее: на карточке есть лица, но новость — цифры.
    infographic = short and ((structural and ratio >= 0.40) or (market_board and ratio >= 0.32))
    return {
        "engine": "heuristic",
        "kind": "infographic" if infographic else "photo",
        "news_in_image": infographic,
        "subtype": "standings" if infographic and "таблиц" in text.lower() else ("ranking" if infographic and market_board else ("stats" if infographic else "other")),
        "structural": structural or (market_board and infographic),
        "market_board": market_board,
        "language": "unknown",
        "summary_ru": "",
        "facts": [],
        "texts": [],
        "numbers": [],
        "watermark": "none",
        "watermark_share": 0.0,
        "graphic_ratio": round(ratio, 3),
        "cue": cue,
        "worth_vision": cue or flat,
    }


def _prompt(story: dict) -> str:
    return f"""Ты бильд-редактор русскоязычного футбольного канала. Посмотри на картинку из поста.

Подпись поста: {story.get('title') or ''}
{(story.get('summary') or '')[:300]}

Определи:
- kind: photo — обычное фото людей/матча; infographic — таблица, статистика, рейтинг, список, турнирная сетка, претенденты, составы, графика с цифрами, карточка Transfermarkt со списком рыночных стоимостей; poster — афиша/постер с крупным текстом; screenshot — скриншот текста/соцсети.
- news_in_image: true, если суть новости передаёт сама картинка (без неё новость не понять: таблица, топ, претенденты, цифры, список новых рыночных стоимостей нескольких игроков). Для фото одного игрока с подписью — false. Список оценок с несколькими суммами — всегда true, даже если на карточке есть портреты.
- subtype: standings — турнирная таблица; stats — статистика игрока/команды; ranking — топ/рейтинг; nominees — претенденты/номинанты; lineup — состав; fixtures — календарь; results — результаты; draw — жеребьёвка; comparison — сравнение; quote — цитата; other.
- language: язык надписей на картинке (ru, en, es, it, de, fr, pt...) или none.
- summary_ru: 1–2 предложения по-русски, что сообщает картинка. Только то, что на ней написано.
- facts: до 8 ключевых строк с картинки по-русски, цифры дословно (например «1. Кейн — 21 гол»).
- texts: все надписи НЕ на русском и их перевод на русский. Имена и клубы — устоявшейся русской формой (Kane → Кейн, Bayern → «Бавария»). Цифры и даты не трогай. Если всё на русском — пустой массив.
- numbers: все числа на картинке в порядке чтения, дословно как написаны.
- watermark: top или bottom, если у края картинки есть полоса с логотипом или подписью чужого СМИ/канала, иначе none. watermark_share — доля высоты этой полосы (0–0.2).
Если news_in_image=false — summary_ru, facts, texts и numbers оставь пустыми.
"""


def analyze(story: dict, path: Path) -> dict:
    """Gemini Vision только при признаках инфографики; обычное фото без подсказок решает эвристика бесплатно."""
    guess = heuristic(story, path)
    if not guess["worth_vision"]:
        return {**guess, "engine": "heuristic-skip"}
    try:
        data, model = generate_json(_prompt(story), SCHEMA, temperature=0.0, images=[image_part(_jpeg(path))])
    except GeminiUnavailable as exc:
        return {**guess, "detail": str(exc)}
    data["engine"] = model
    data["graphic_ratio"] = guess["graphic_ratio"]
    data["market_board"] = guess.get("market_board")
    data["watermark_share"] = max(0.0, min(0.2, float(data.get("watermark_share") or 0)))
    return data


# Графика, где новость — сама картинка. Портрет игрока и чужой постер сюда не входят: их пересобирает Kie.
DATA_SUBTYPES = {"standings", "ranking", "nominees", "fixtures", "draw", "comparison", "results"}
_FLAT_GRAPHIC = 0.55


def _listed(analysis: dict) -> bool:
    numbers = [str(item).strip() for item in (analysis.get("numbers") or []) if str(item).strip()]
    facts = [str(item).strip() for item in (analysis.get("facts") or []) if str(item).strip()]
    return len(numbers) >= 3 or len(facts) >= 3


def is_infographic(analysis: dict) -> bool:
    """Таблица, рейтинг, сетка и любой список цифр идут в перерисовку Kie. Фото человека — обычная карточка."""
    kind = analysis.get("kind")
    subtype = str(analysis.get("subtype") or "")
    news = analysis.get("news_in_image")
    if subtype in {"quote", "lineup"}:
        return False
    # Доска с цифрами остаётся доской, даже если на ней портреты и модель назвала кадр фото.
    if (analysis.get("roster") or analysis.get("market_board")) and news is True:
        return True
    # Бюллетень и топ с крупным портретом сбоку: новость — список, а не лицо.
    if subtype in DATA_SUBTYPES and news is True and _listed(analysis):
        return True
    if kind == "photo":
        return False
    if _listed(analysis) and news is True and kind in {"infographic", "screenshot", "poster"}:
        return True
    if analysis.get("structural") and kind == "infographic":
        return True
    if subtype == "stats":
        ratio = analysis.get("graphic_ratio")
        if ratio is None or float(ratio) < _FLAT_GRAPHIC:
            return False
        return kind == "infographic" and news is not False
    if subtype in DATA_SUBTYPES:
        return kind in {"infographic", "poster", "screenshot"} and news is not False
    if kind == "infographic" and news is not False and subtype in {"", "other"}:
        ratio = analysis.get("graphic_ratio")
        if ratio is not None and float(ratio) < _FLAT_GRAPHIC:
            return False
        return True
    return False


def needs_translation(analysis: dict) -> bool:
    language = str(analysis.get("language") or "").lower()
    pairs = [item for item in analysis.get("texts") or [] if item.get("src") and item.get("ru") and item["src"] != item["ru"]]
    return bool(pairs) and language not in {"", "ru", "none", "unknown"}


def label_for(analysis: dict) -> str:
    return SUBTYPE_LABEL.get(str(analysis.get("subtype") or ""), DEFAULT_LABEL)


def _norm_number(value: str) -> str:
    return re.sub(r"[\s\u00a0]", "", str(value)).replace(",", ".").strip(".")


def numbers_of(path: Path) -> list[str]:
    data, _model = generate_json(
        "Выпиши все числа на картинке в порядке чтения, дословно как написаны. Только числа.",
        NUMBERS_SCHEMA,
        temperature=0.0,
        images=[image_part(_jpeg(path))],
    )
    return [str(item) for item in data.get("numbers") or []]


def same_numbers(before: list[str], after: list[str]) -> bool:
    """Перевод не имеет права менять ни одной цифры."""
    left = Counter(_norm_number(item) for item in before if _norm_number(item))
    right = Counter(_norm_number(item) for item in after if _norm_number(item))
    return bool(left) and left == right
