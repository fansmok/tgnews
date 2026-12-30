"""Один переносимый JSON на канал. Проверка без сети, моделей и записи в память."""
from __future__ import annotations

import re
from pathlib import Path

from newsagent.telegram_ids import is_private, private_tag, source_handle

STYLES = {"pace", "feature", "tactics"}
VISUAL_KEYS = {"footer", "primary", "accent", "panel", "footer_color", "look", "reference", "references"}
ALLOWED = {"name", "sport", "topic", "include", "exclude", "prioritize", "sources", "voice",
           "editorial", "icon", "crests", "visual", "score", "hours", "windows"}


def _object(value, keys: set, path: str) -> dict:
    if not isinstance(value, dict):
        raise ValueError(f"{path} должен быть объектом")
    unknown = set(value) - keys
    if unknown:
        raise ValueError(f"{path} содержит неизвестные ключи {', '.join(sorted(unknown))}")
    return value


def _text(value, field: str, limit: int = 120) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > limit or any(ord(ch) < 32 for ch in value):
        raise ValueError(f"{field} требует непустую строку до {limit} символов")
    return value.strip()


def source_rows(sources: list) -> list[dict]:
    if not isinstance(sources, list) or not sources:
        raise ValueError("Добавьте хотя бы один источник в sources")
    rows = {}
    for source in sources:
        item = {"handle": source} if isinstance(source, str) else _object(source, {"handle", "weight"}, "sources")
        raw = _text(item.get("handle"), "sources.handle")
        handle = source_handle(raw)
        weight = item.get("weight", 5)
        label = "закрытого канала" if is_private(handle) else f"@{handle}"
        if type(weight) is not int or not 1 <= weight <= 10:
            raise ValueError(f"Вес {label} должен быть целым от 1 до 10")
        if handle in rows:
            raise ValueError(f"Один и тот же источник указан дважды")
        source_id = f"private-{private_tag(handle)}" if is_private(handle) else f"tg-{handle}"
        rows[handle] = {"id": source_id, "handle": handle, "weight": weight}
    return list(rows.values())


def grid_from(windows: list) -> dict:
    """Первый элемент — точное открытие, затем диапазоны в пределах тех же суток."""
    def clock(raw: str) -> tuple[int, int]:
        if not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", raw):
            raise ValueError("Время должно быть в формате ЧЧ:ММ по Москве")
        return int(raw[:2]), int(raw[3:])

    if not isinstance(windows, list) or not windows or not all(isinstance(v, str) for v in windows):
        raise ValueError("В windows укажите открытие и затем окна выпуска")
    opening = clock(windows[0])
    start = 60 * opening[0] + opening[1]
    if not 480 <= start <= 1409:
        raise ValueError("Открытие допустимо с 08:00 до 23:29")
    bands = [[*divmod(max(480, start - 30), 60), *divmod(start + 30, 60)]]
    previous = start + 30
    for window in windows[1:]:
        left, _, right = window.partition("-")
        lo, hi = clock(left.strip()), clock(right.strip())
        if lo > hi or lo[0] * 60 + lo[1] - previous < 15:
            raise ValueError("Окна должны идти по порядку с интервалом от 15 минут. Первое окно кончается через 30 минут после открытия")
        bands.append([*lo, *hi])
        previous = hi[0] * 60 + hi[1]
    return {"opening": list(opening), "earliest": [8, 0], "daily_posts": len(bands), "bands": bands}


def _reference(root: Path, filename: str) -> None:
    value = _text(filename, "reference", 240)
    if value != filename:
        raise ValueError("Уберите пробелы в начале и конце пути референса")
    if value == "auto":
        return
    path = Path(value)
    if (path.is_absolute() or ".." in path.parts or not path.parts or path.parts[0] not in {"assets", "profiles"}
            or path.suffix.lower() not in {".jpg", ".jpeg", ".png", ".webp"}
            or not (root / path).resolve().is_relative_to(root.resolve() / path.parts[0])):
        raise ValueError("Референс должен быть изображением из assets/ или profiles/")


def validate_voice(value: dict) -> None:
    voice = _object(value, {"mode", "tone", "label", "gap", "rate"}, "voice")
    if voice.get("mode", "fan") not in ("fan", "author", "off"):
        raise ValueError("Режим реплики должен быть fan, author или off")
    for key, size in (("label", 32), ("tone", 300)):
        if key in voice:
            _text(voice[key], f"voice.{key}", size)
    rate = voice.get("rate", 100)
    if type(rate) is not int or not 0 <= rate <= 100:
        raise ValueError("voice.rate задаёт целую долю в процентах от 0 до 100")
    gap = voice.get("gap", 1)
    if type(gap) is not int or not 0 <= gap <= 20:
        raise ValueError("voice.gap задаёт от 0 до 20 постов без реплики")


def validate(data: dict, root: Path) -> None:
    _object(data, ALLOWED, "Профиль")
    if re.search(r"(?:t\.me/(?:\+|joinchat/)|tg://join|https?://[^\s]+/automations?/|Bearer\s+\S+)", str(data), re.I):
        raise ValueError("Приглашения, адреса автоматизации и ключи должны оставаться в секретах")
    for key in ("name", "sport", "topic"):
        _text(data.get(key), key)
    if "editorial" in data:
        _text(data["editorial"], "editorial", 500)
    football = data["sport"].strip().lower() in ("футбол", "football")
    for key in ("include", "exclude", "prioritize"):
        words = data.get(key, [])
        if not isinstance(words, list) or len(words) > 250:
            raise ValueError(f"{key} должен быть списком до 250 фраз")
        for word in words:
            value = _text(word, key, 70)
            if "*" in value[:-1] or not re.search(r"\w", value):
                raise ValueError(f"{key} допускает звёздочку только в конце слова")
    if not football and not data.get("include"):
        raise ValueError("Для другого вида спорта укажите ключевые слова темы в include")
    if type(data.get("crests", football)) is not bool or (not football and data.get("crests")):
        raise ValueError("crests включает гербы только для футбола")
    if "icon" in data:
        icon = _text(data["icon"], "icon", 12)
        if not re.fullmatch(r"[\U0001F000-\U0001FAFF\u2600-\u27BF\uFE0F\u200D]+", icon):
            raise ValueError("В icon нужен спортивный эмодзи")
    if data.get("score", "standard") not in ("standard", "points", "none"):
        raise ValueError("score должен быть standard, points или none")
    source_rows(data.get("sources"))
    validate_voice(data.get("voice", {}))
    v = _object(data.get("visual"), VISUAL_KEYS, "visual")
    _text(v.get("footer"), "visual.footer", 28)
    for key in ("primary", "accent", "panel", "footer_color"):
        if key in v and not re.fullmatch(r"#[a-fA-F0-9]{6}", str(v[key])):
            raise ValueError(f"visual.{key} требует цвет #RRGGBB")
    if "look" in v:
        _text(v["look"], "visual.look", 360)
    if "reference" in v:
        _reference(root, v["reference"])
    for key, item in _object(v.get("references", {}), STYLES, "visual.references").items():
        _object(item, {"file", "look"}, key)
        _reference(root, item.get("file"))
        _text(item.get("look"), key + ".look", 360)
    if "windows" in data:
        grid_from(data["windows"])
    if "hours" in data:
        hours = data["hours"]
        if not isinstance(hours, list) or len(hours) != 3 or not all(type(h) is int for h in hours) or not 1 <= hours[0] <= hours[1] <= hours[2] <= 72:
            raise ValueError("В hours задайте три окна свежести по возрастанию от 1 до 72 часов")


def apply(base: dict, data: dict, name: str, root: Path) -> dict:
    validate(data, root)
    sport = data["sport"].strip().lower()
    football = sport in ("футбол", "football")
    result = {**base, **data, "id": name, "football": football, "voice": data.get("voice", {})}
    result.setdefault("crests", football)
    result.setdefault("icon", "⚽" if football else "🏅")
    v = {"reference": "auto", **data["visual"]} if not football else data["visual"]
    visual = {**base["visual"], **v}
    if "reference" in v or not football:
        visual["references"] = v.get("references", {})
        visual["look"] = v.get("look", "Сохрани характер света образца, сцену и экипировку исходного вида спорта.")
    if v.get("reference") == "auto":
        from newsagent.palette_reference import LOOKS
        visual["references"] = {**{key: {"file": "auto", "look": look} for key, look in LOOKS.items()},
                                **visual["references"]}
    if "accent" in v and "footer_color" not in v:
        visual["footer_color"] = v["accent"]
    visual["color_roles"] = [["green", "основной"], ["panel", "фон"], ["black", "тени"], ["yellow", "акцент"]]
    result["visual"] = visual
    # Новая сетка основного канала не меняет расписания самостоятельных каналов.
    result["grid"] = grid_from(data.get("windows", ["10:00", "13:30-14:30", "16:30-17:30", "19:30-20:30"]))
    return result


def automatic_grid(config: dict) -> dict:
    """Равномерная сетка с шагом пять минут. Проверяется до запуска выпуска."""
    def minute(key: str) -> int:
        raw = config.get(key)
        if not isinstance(raw, str) or not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5][05]", raw):
            raise ValueError(f"grid.{key} задаётся как ЧЧ:ММ с шагом 5 минут")
        return int(raw[:2]) * 60 + int(raw[3:])

    start, end = minute("start"), minute("end")
    count = config.get("daily_posts")
    if not 480 <= start < end or type(count) is not int or count < 1 or (count - 1) * 15 > end - start:
        raise ValueError("Проверьте grid. Начало с 08:00, минимум 15 минут между постами, daily_posts — целое от 1")
    step = (end - start) / max(1, count - 1)
    bands = []
    for i in range(count):
        center = start + 5 * round(i * step / 5)
        margin = 5 * max(0, min(2, int((step - 15) // 10)))
        left = max(480, start - 30) if not i else center - margin
        right = min(end, center + (min(30, int(step) - 15) if not i and count > 1 else margin))
        bands.append([*divmod(left, 60), *divmod(right, 60)])
    return {**config, "opening": list(divmod(start, 60)), "earliest": [8, 0], "bands": bands}
