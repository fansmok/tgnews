from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from newsagent.runtime import iso, parse_iso

MSK = ZoneInfo("Europe/Moscow")
# Эмодзи, тире, точки, ** перед временем («⏰ 20:00», «— 18:30», «...20:45», «**20:00**»).
LEAD_NOISE = re.compile(r"^[^\w]+")
# Время в начале строки: «20:00», «18-40», «20.45».
TIME_START = re.compile(r"^(\d{1,2})[:.-](\d{2})(?!\d)")
# Время внутри строки — только через двоеточие: «в 20:00», «15:00, 17:00 и 19:00».
TIME_INLINE = re.compile(r"(?<![\d:])(\d{1,2}):(\d{2})(?!\d)")
# «перекрываем в 18:30», «до 23:00» — это конец паузы, а не новая реклама.
UNTIL_AT = re.compile(r"(?<!\w)до\s+(\d{1,2})[:.](\d{2})", re.IGNORECASE)
# «05.12», «5/12/2026». Месяц двумя цифрами: «1.5 часа топа» — не дата.
DATE_IN_TEXT = re.compile(r"(?<![\d.,])(\d{1,2})[./](0[1-9]|1[0-2])(?:[./](\d{2,4}))?(?![\d.,]?\d)")
CANCEL_PHRASES = ("без рекламы", "рекламы нет", "отмена рекламы")
# «перекрываем в 22:55», «завтра перекрываем эту рекламу в 09:00»
COVER_AT = re.compile(r"перекрыва\w*.{0,40}?(\d{1,2})[:.-](\d{2})", re.IGNORECASE)
# «(топ 20 минут)», «топ 15 мин», «1.5 часа топа», «2 ч топ»
HOLD_AFTER_TOP = re.compile(r"топ\w*\s*(\d+(?:[.,]\d+)?)\s*(мин|час|ч)", re.IGNORECASE)
HOLD_BEFORE_TOP = re.compile(r"(\d+(?:[.,]\d+)?)\s*(мин|час|ч)\w*\.?\s+топ", re.IGNORECASE)
# Пост с вечера: «00:20» — это уже следующая ночь, а не прошедшая.
NIGHT_UNTIL_HOUR = 6
EVENING_FROM_HOUR = 12


def is_broadcast(text: str) -> bool:
    return bool(re.search(r"\b(?:транс(?:а|е|у|ы|ой)?|трансл|трансляци\w*)\b", text or "", re.IGNORECASE))


def hold_minutes(text: str) -> int | None:
    """Сколько реклама держится в топе, если пост это назвал."""
    match = HOLD_AFTER_TOP.search(text or "") or HOLD_BEFORE_TOP.search(text or "")
    if not match:
        return None
    value = float(match.group(1).replace(",", "."))
    minutes = value if match.group(2).lower().startswith("мин") else value * 60
    # Явно ошибочные числа из webhook не должны переполнять timedelta.
    return round(minutes) if 0.5 < minutes <= 366 * 24 * 60 else None


def _lines(text: str) -> list[str]:
    cleaned = text.replace("\xa0", " ")
    return [line.strip() for line in cleaned.splitlines() if line.strip()]


def _clean(line: str) -> str:
    return LEAD_NOISE.sub("", line).strip()


def _line_slots(line: str) -> list[tuple[int, int, str]]:
    """Отделяем начало размещения от его уточнений до следующего времени в строке."""
    clean = _clean(line)
    covers = {m.start(1) for pattern in (COVER_AT, UNTIL_AT) for m in pattern.finditer(clean)}
    start = TIME_START.match(clean)
    starts = [start] if start else []
    starts.extend(m for m in TIME_INLINE.finditer(clean) if m.start() not in covers and m.start() != 0)
    result = []
    for i, match in enumerate(starts):
        hour, minute = int(match.group(1)), int(match.group(2))
        if hour <= 23 and minute <= 59:
            end = starts[i + 1].start() if i + 1 < len(starts) else len(clean)
            begin = match.start() if i else 0
            result.append((hour, minute, clean[begin:end]))
    return result


def _split_date(lines: list[str]) -> tuple[list[str], re.Match | None]:
    """05.12 перед расписанием — дата. Одиночное 20.10 остаётся временем."""
    for i, line in enumerate(lines[:3]):
        clean = _clean(line)
        match = DATE_IN_TEXT.search(clean)
        if not match:
            continue
        if any(m.start(1) == match.start() for pattern in (UNTIL_AT, COVER_AT) for m in pattern.finditer(clean)):
            continue
        if not match.start() and not match.group(3) and "." in match.group() and int(match.group(1)) <= 23:
            header = not clean[match.end():].strip(" :—-") and not any(_line_slots(row) for row in lines[:i])
            if not TIME_INLINE.search(clean) and not (header and any(_line_slots(row) for row in lines[i + 1:])):
                continue
        return [*lines[:i], clean[:match.start()] + clean[match.end():], *lines[i + 1:]], match
    return lines, None


def looks_like_ad_post(text: str) -> bool:
    lines = _lines(text)
    if not lines:
        return False
    lowered = text.lower()
    if any(phrase in lowered for phrase in CANCEL_PHRASES):
        return True
    if COVER_AT.search(text) or UNTIL_AT.search(text) or hold_minutes(text):
        return True
    return any(_line_slots(line) for line in _split_date(lines)[0])


def _target_date(lines: list[str], message_dt: datetime, match):
    head = " ".join(TIME_START.sub("", _clean(line)) for line in lines[:3]).lower()
    base = message_dt.astimezone(MSK).date()
    # «сегодня ночная, до 09:00 завтра» — старт сегодня. «Завтра» само по себе сдвигает день.
    if "завтра" in head and "сегодня" not in head:
        return base + timedelta(days=1)
    if match:
        day = int(match.group(1))
        month = int(match.group(2))
        year_raw = match.group(3)
        year = base.year if not year_raw else int(year_raw)
        if not year_raw and base.month == 12 and month == 1:
            year += 1
        if year < 100:
            year += 2000
        try:
            return base.replace(year=year, month=month, day=day)
        except ValueError:
            return base
    return base


def _clock(target, hour: int, minute: int) -> datetime | None:
    if hour > 23 or minute > 59:
        return None
    return datetime(target.year, target.month, target.day, hour, minute, tzinfo=MSK)


def _after_midnight(moment: datetime, message_dt: datetime) -> datetime:
    """Вечерний пост «сегодня … 00:20» говорит о ближайшей ночи."""
    posted = message_dt.astimezone(MSK)
    if moment.date() == posted.date() and moment.hour < NIGHT_UNTIL_HOUR and posted.hour >= EVENING_FROM_HOUR:
        return moment + timedelta(days=1)
    return moment


def _cover_after(text: str, start: datetime) -> datetime | None:
    match = COVER_AT.search(text or "") or UNTIL_AT.search(text or "")
    if not match:
        return None
    cover = _clock(start.date(), int(match.group(1)), int(match.group(2)))
    if cover is None:
        return None
    if cover <= start:
        cover += timedelta(days=1)
    return cover


def parse_ad_post(text: str, message_dt: datetime) -> dict | None:
    if not looks_like_ad_post(text):
        return None
    lines, date_match = _split_date(_lines(text))
    target = _target_date(lines, message_dt, date_match)
    lowered = "\n".join(lines).lower()
    cancelled = any(phrase in lowered for phrase in CANCEL_PHRASES)
    rows = [(line, _line_slots(line)) for line in lines]
    header = [line for line, slots in rows if not slots]
    header_broadcast = any(is_broadcast(line) for line in header)
    header_hold = next((hold_minutes(line) for line in header if hold_minutes(line)), None)
    items_map: dict[str, dict] = {}
    previous = None
    for line, slots in rows:
        if not slots and previous:
            cover = _cover_after(line, parse_iso(previous["time"]))
            if cover:
                previous["cover"] = iso(cover)
        for hour, minute, fragment in slots:
            moment = _after_midnight(_clock(target, hour, minute), message_dt)
            item: dict = {
                "time": iso(moment),
                "kind": "broadcast" if is_broadcast(fragment) or header_broadcast else "regular",
                "label": line,
            }
            hold = hold_minutes(fragment) or header_hold
            if hold:
                item["hold_min"] = hold
            cover = _cover_after(fragment, moment)
            if cover:
                item["cover"] = iso(cover)
            known = items_map.get(item["time"])
            if known is None or item["kind"] == "broadcast":
                items_map[item["time"]] = item
            previous = items_map[item["time"]]
    items = [items_map[key] for key in sorted(items_map)]
    modifier = None
    if not items and not cancelled:
        # «Там 1.5 часа топа! Перекрываем в 18:30» — уточнение к последней рекламе дня.
        joined = " ".join(lines)
        cover_match = COVER_AT.search(joined) or UNTIL_AT.search(joined)
        cover = _clock(target, int(cover_match.group(1)), int(cover_match.group(2))) if cover_match else None
        cover = _after_midnight(cover, message_dt) if cover else None
        hold = hold_minutes(joined)
        if cover or hold:
            modifier = {"cover": iso(cover) if cover else None, "hold_min": hold}
    return {
        "target_date": target.isoformat(),
        "cancelled": cancelled and not items,
        "message_at": iso(message_dt),
        "slots": [item["time"] for item in items],
        "items": items,
        "modifier": modifier,
        "raw": text.strip(),
    }


def _comparable_text(text: str) -> str:
    return " ".join((text or "").replace("\xa0", " ").split())


def latest_versions(messages: list[dict]) -> list[dict]:
    """Правка поста (тот же message_id) заменяет старую версию; повтор того же текста не нужен."""
    seen: dict = {}
    for message in messages:
        key = (str(message["message_id"]) if message.get("message_id") else
               (message["message_at"].astimezone(MSK).date(), _comparable_text(message["text"])))
        known = seen.get(key)
        if known is None or message["message_at"] > known["message_at"]:
            seen[key] = message

    def order(row: dict):
        identifier = str(row.get("message_id") or "")
        return row["message_at"], int(identifier) if identifier.isdecimal() else 0

    return sorted(seen.values(), key=order)


def _apply_modifier(items: dict[str, dict], target_date: str, modifier: dict) -> None:
    same_day = [item for item in items.values() if item["day"] == target_date]
    if modifier.get("cover"):
        cover = parse_iso(modifier["cover"])
        same_day = [item for item in same_day if parse_iso(item["time"]) < cover]
    if not same_day:
        return
    target = max(same_day, key=lambda item: item["time"])
    if modifier.get("cover"):
        target["cover"] = modifier["cover"]
        target["hold_min"] = int((parse_iso(modifier["cover"]) - parse_iso(target["time"])).total_seconds() // 60)
    elif modifier.get("hold_min"):
        target["hold_min"] = modifier["hold_min"]
        target.pop("cover", None)


def select_ad_entries(messages: list[dict], *, initial: list[dict] | None = None, keep_source: bool = False) -> list[dict]:
    """Все рекламы из постов канала: каждый пост добавляет свои, «без рекламы» снимает день.

    messages: каждый {text, message_at[, message_id]}, порядок любой.
    Возвращает [{'time': iso, 'kind': regular|broadcast[, 'hold_min': int][, 'cover': iso]}].
    """
    items = {
        item["time"]: {**item, "day": item.get("source_day") or parse_iso(item["time"]).date().isoformat()}
        for item in initial or []
    }
    for message in latest_versions(messages):
        stamp = message["message_at"]
        source_id = str(message.get("message_id") or "")

        def newer(entry: dict) -> bool:
            return bool(entry.get("source_at") and parse_iso(entry["source_at"]) > stamp)

        # При недоступности канала заменяем только строки, полученные из исправленного сообщения.
        if source_id:
            previous = [item for item in items.values() if item.get("source_id") == source_id]
            if any(newer(item) for item in previous):
                continue
            for item in previous:
                if item.get("source_at") != iso(stamp):
                    items.pop(item["time"])

        parsed = parse_ad_post(message["text"], message["message_at"])
        if not parsed:
            continue
        day = parsed["target_date"]
        if parsed["cancelled"]:
            items = {key: item for key, item in items.items() if item["day"] != day or newer(item)}
            continue
        if parsed.get("modifier"):
            _apply_modifier({k: v for k, v in items.items() if not newer(v)}, day, parsed["modifier"])
            continue
        for item in parsed["items"]:
            entry = {key: value for key, value in item.items() if key in {"time", "kind", "hold_min", "cover"}}
            entry["day"] = day
            entry.update(source_id=source_id, source_at=iso(stamp), source_day=day)
            known = items.get(entry["time"])
            if known:
                same_message = source_id and known.get("source_id") == source_id and known.get("source_at") == iso(stamp)
                if newer(known) or same_message:
                    continue
                if known["kind"] == "broadcast":
                    entry["kind"] = "broadcast"
                for key in ("hold_min", "cover"):
                    if key in known and key not in entry:
                        entry[key] = known[key]
            items[entry["time"]] = entry
    exclude = {"day"} if keep_source else {"day", "source_id", "source_at", "source_day"}
    return [{k: v for k, v in items[key].items() if k not in exclude} for key in sorted(items)]


def combine_ad_messages(channel_messages: list[dict], inbox_messages: list[dict]) -> list[dict]:
    """Канал и только что пришедший пост. Сверху самый новый, его расписание и берётся."""
    rows = []
    for message in [*inbox_messages, *channel_messages]:
        text = str(message.get("text") or "").strip()
        moment = message.get("message_at")
        if not text or moment is None:
            continue
        rows.append({**message, "text": text, "message_at": moment})
    rows.sort(key=lambda item: item["message_at"], reverse=True)
    return rows


def _coerce_moment(raw, now: datetime) -> datetime:
    if raw is None or raw == "":
        return now
    if isinstance(raw, (int, float)) or (isinstance(raw, str) and raw.strip().isdigit()):
        return datetime.fromtimestamp(int(raw), tz=timezone.utc)
    return parse_iso(str(raw))


def payload_from_body(raw: str) -> dict | None:
    """Тело вебхука — текст поста как в канале. JSON с полем text тоже принимается."""
    raw = raw.strip()
    if not raw:
        return None
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        return {"text": raw}
    if isinstance(payload, str) and payload.strip():
        return {"text": payload.strip()}
    if isinstance(payload, dict):
        if isinstance(payload.get("context"), str) and not payload.get("text"):
            return {**payload, "text": payload["context"]}
        return payload
    return {"text": raw}


def message_from_webhook(payload: dict, now: datetime) -> dict | None:
    """Текст поста из тела вебхука Make. Время строки расписания дальше считается московским."""
    post = payload.get("channel_post") or payload.get("edited_channel_post") or payload.get("message") or payload
    if not isinstance(post, dict):
        return None
    text = str(post.get("text") or post.get("caption") or "").strip()
    if not text:
        return None
    raw_date = next((post.get(key) for key in ("edit_date", "date", "message_at") if post.get(key) not in (None, "")), None)
    return {"text": text, "message_at": _coerce_moment(raw_date, now)}


def select_ads(messages: list[dict]) -> list[str]:
    return [item["time"] for item in select_ad_entries(messages)]
