from __future__ import annotations

import random
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from newsagent.runtime import parse_iso

MSK = ZoneInfo("Europe/Moscow")
SLOT = timedelta(minutes=30)
AD_HOLD = timedelta(hours=1)
BROADCAST_HOLD = timedelta(minutes=15)
WINDOW_START = time(9, 30)
REGULAR_LEAD = timedelta(minutes=45)
OVERWRITE_LEAD = timedelta(minutes=70)
BROADCAST_LEAD = timedelta(minutes=25)
LATE_GRACE = timedelta(seconds=180)
OVERWRITE_LATE = timedelta(minutes=20)
SCHEDULE_BUFFER = timedelta(seconds=20)
MIN_GAP = timedelta(minutes=45)
OVERWRITE_MERGE = timedelta(minutes=15)
REGULAR_STEP = timedelta(minutes=5)
DAILY_REGULAR_POSTS = 4
# Четыре окна. Минута внутри окна стабильна на дату. Утро готовит все сразу и ставит отложку.
POST_BANDS: tuple[tuple[int, int, int, int], ...] = (
    (9, 30, 10, 30),
    (13, 30, 14, 30),
    (16, 30, 17, 30),
    (19, 30, 20, 30),
)
BATCH_FROM = time(8, 0)


def midnight(day: date) -> datetime:
    return datetime(day.year, day.month, day.day, tzinfo=MSK)


def _day_rng(day: date) -> random.Random:
    return random.Random(day.toordinal() ^ 0xF00BA11)


def _band_bounds(day: date, band: tuple[int, int, int, int]) -> tuple[datetime, datetime]:
    sh, sm, eh, em = band
    start = datetime(day.year, day.month, day.day, sh, sm, tzinfo=MSK)
    end = datetime(day.year, day.month, day.day, eh, em, tzinfo=MSK)
    return start, end


def baseline_slots(day: date) -> list[datetime]:
    rng = _day_rng(day)
    moments: list[datetime] = []
    for band in POST_BANDS:
        start, end = _band_bounds(day, band)
        span_minutes = max(0, int((end - start).total_seconds() // 60))
        if span_minutes <= 0:
            continue
        offset = (rng.randint(0, span_minutes) // 5) * 5
        moments.append(start + timedelta(minutes=offset))
    return sorted(moments)


def regular_slot_window(day: date, moment: datetime) -> tuple[datetime, datetime] | None:
    moment = moment.astimezone(MSK)
    for band in POST_BANDS:
        start, end = _band_bounds(day, band)
        if start <= moment <= end:
            # Первое окно само и есть время выхода: пост не уходит раньше 9:30.
            return start, end + LATE_GRACE
    return None


def regular_slots(day: date) -> list[datetime]:
    return baseline_slots(day)


def _ad_hold(item: dict, dt: datetime, kind: str) -> timedelta:
    if isinstance(item.get("hold"), timedelta):
        return item["hold"]
    cover = item.get("cover")
    if cover:
        cover_dt = parse_iso(cover) if isinstance(cover, str) else cover
        if cover_dt > dt:
            return cover_dt - dt
    if item.get("hold_min"):
        return timedelta(minutes=int(item["hold_min"]))
    return BROADCAST_HOLD if kind == "broadcast" else AD_HOLD


def _normalize_ads(ads: list) -> list[dict]:
    normalized: list[dict] = []
    for item in ads:
        if isinstance(item, dict):
            dt = item["time"]
            if isinstance(dt, str):
                dt = parse_iso(dt)
            kind = item.get("kind", "regular")
            hold = _ad_hold(item, dt, kind)
        elif isinstance(item, str):
            dt = parse_iso(item)
            kind = "regular"
            hold = AD_HOLD
        elif isinstance(item, datetime):
            dt = item
            kind = getattr(item, "ad_kind", "regular")
            hold = BROADCAST_HOLD if kind == "broadcast" else AD_HOLD
        else:
            continue
        normalized.append({"time": dt.astimezone(MSK), "kind": kind, "hold": hold})
    normalized.sort(key=lambda x: x["time"])
    return normalized


def blackout_intervals(ads: list) -> list[tuple[datetime, datetime]]:
    return [(ad["time"], ad["time"] + ad["hold"]) for ad in _normalize_ads(ads)]


def in_blackout(moment: datetime, ads: list) -> bool:
    moment = moment.astimezone(MSK)
    return any(start <= moment < end for start, end in blackout_intervals(ads))


def overwrite_slots(ad: dict) -> list[tuple[datetime, str]]:
    """Первое перебитие — ровно конец паузы. Обычная: +30 мин; трансляция: +30 мин и не раньше T+1:30."""
    t = ad["time"]
    first = t + ad.get("hold", BROADCAST_HOLD if ad["kind"] == "broadcast" else AD_HOLD)
    if ad["kind"] == "broadcast":
        return [
            (first, "broadcast_overwrite"),
            (first + timedelta(minutes=30), "broadcast_overwrite"),
            (max(t + timedelta(minutes=90), first + timedelta(minutes=60)), "broadcast_overwrite"),
        ]
    return [
        (first, "ad_overwrite"),
        (first + timedelta(minutes=30), "ad_overwrite"),
    ]


def _overwrites(ads_norm: list[dict], chosen: list[dict]) -> dict[datetime, str]:
    """Первое перебитие каждой рекламы — всегда на своей минуте. Добивающие (2-е, 3-е) двух соседних реклам
    сливаются, если ближе 15 мин к уже стоящему перебитию: один пост и так опускает обе."""
    firsts: dict[datetime, str] = {}
    extras: list[tuple[datetime, str]] = []
    for ad in chosen:
        for index, (moment, reason) in enumerate(overwrite_slots(ad)):
            key = moment.replace(second=0, microsecond=0)
            if in_blackout(key, ads_norm):
                continue
            if index == 0:
                firsts.setdefault(key, reason)
            else:
                extras.append((key, reason))
    found = dict(firsts)
    for key, reason in sorted(extras):
        if key in found or any(abs(key - other) < OVERWRITE_MERGE for other in found):
            continue
        found[key] = reason
    return found


def first_overwrites(ads: list) -> set[datetime]:
    """Конец паузы каждой рекламы: перебитие ровно в эту минуту обязательно и не переносится."""
    norm = _normalize_ads(ads)
    ends = {(ad["time"] + ad["hold"]).replace(second=0, microsecond=0) for ad in norm}
    return {moment for moment in ends if not in_blackout(moment, norm)}


def overwrite_minutes(ads: list) -> dict[datetime, str]:
    """Все минуты перебитий по всем известным рекламам (с учётом пауз и слияния)."""
    norm = _normalize_ads(ads)
    return _overwrites(norm, norm)


def regular_conflict(moment: datetime, ads_norm: list[dict], others: list[datetime]) -> bool:
    """Обычный пост: не в паузе, не за 45 мин до рекламы (утонет) и не ближе 45 мин к другому посту."""
    if in_blackout(moment, ads_norm):
        return True
    if any(timedelta(0) <= ad["time"] - moment < MIN_GAP for ad in ads_norm):
        return True
    return any(abs(moment - other) < MIN_GAP for other in others)


def _regular_minute(day: date, band: tuple[int, int, int, int], base: datetime, ads_norm: list[dict], others: list[datetime]) -> datetime | None:
    """Минута окна: обычная минута дня, а если там реклама — ближайшая свободная внутри того же окна."""
    start, end = _band_bounds(day, band)
    steps = int((end - start).total_seconds() // REGULAR_STEP.total_seconds())
    candidates = sorted(
        (start + REGULAR_STEP * index for index in range(steps + 1)),
        key=lambda moment: (abs(moment - base), moment),
    )
    return next((moment for moment in candidates if not regular_conflict(moment, ads_norm, others)), None)


def day_slots(day: date, ads: list) -> list[tuple[datetime, str]]:
    """Перебития рекламы этого дня + обычные окна. Обычное окно выпадает, только если в нём не нашлось минуты."""
    norm_ads = _normalize_ads(ads)
    ads_today = [ad for ad in norm_ads if ad["time"].date() == day]
    overwrites = _overwrites(norm_ads, ads_today)
    planned: list[tuple[datetime, str]] = sorted(overwrites.items())
    for band, base in zip(POST_BANDS, baseline_slots(day)):
        moment = _regular_minute(day, band, base, norm_ads, list(overwrites))
        if moment is not None:
            planned.append((moment, "regular"))
    planned.sort(key=lambda x: x[0])
    return planned


def night_overwrites(day: date, ads: list) -> list[tuple[datetime, str]]:
    """Перебития рекламы следующей ночи (до утренней пачки): их ставит вечерний прогон."""
    norm_ads = _normalize_ads(ads)
    night_end = datetime.combine(day + timedelta(days=1), BATCH_FROM, tzinfo=MSK)
    night = [ad for ad in norm_ads if ad["time"].date() == day + timedelta(days=1) and ad["time"] < night_end]
    return sorted(_overwrites(norm_ads, night).items())


def _candidate_days(now: datetime) -> list[date]:
    now = now.astimezone(MSK)
    return [now.date(), now.date() + timedelta(days=1)]


def _slot_still_open(now: datetime, day: date, moment: datetime, reason: str) -> bool:
    moment = moment.replace(microsecond=0)
    if reason == "regular":
        window = regular_slot_window(day, moment)
        if not window:
            return now <= moment + LATE_GRACE
        _prepare_from, open_until = window
        return now <= open_until
    grace = OVERWRITE_LATE if reason.startswith("ad_overwrite") or reason.startswith("broadcast_overwrite") else LATE_GRACE
    return now <= moment + grace


def _should_prepare(now: datetime, day: date, publish_at: datetime, reason: str, delta: timedelta, ads: list) -> bool:
    if in_blackout(now, ads):
        return True
    if reason.startswith("broadcast_overwrite"):
        return delta <= BROADCAST_LEAD
    if reason.startswith("ad_overwrite"):
        return delta <= OVERWRITE_LEAD
    window = regular_slot_window(day, publish_at)
    if window:
        prepare_from, open_until = window
        return prepare_from <= now <= open_until
    return -LATE_GRACE <= delta <= REGULAR_LEAD


def batch_slots(
    now: datetime,
    ads: list,
    occupied: set[datetime] | None = None,
) -> list[dict]:
    """Все ещё не занятые слоты дня (и перебития ближайшей ночи), которые можно поставить отложкой.

    Перебитие занято только своей точной минутой. Обычное окно занято, если рядом (ближе 45 мин) уже стоит пост:
    так пересчёт после новой рекламы не ставит второй пост в то же окно.
    """
    now = now.astimezone(MSK)
    taken = {item.astimezone(MSK).replace(microsecond=0) for item in (occupied or set())}
    ads_norm = _normalize_ads(ads)
    today = now.date()
    # Перебития нужны в любое время суток: реклама вчера в 23:00 или пост рекламы после полуночи.
    recent = [ad for ad in ads_norm if ad["time"].date() in {today - timedelta(days=1), today}]
    candidates: dict[datetime, str] = dict(_overwrites(ads_norm, recent))
    for moment, reason in night_overwrites(today, ads_norm):
        candidates.setdefault(moment, reason)
    if now.timetz().replace(tzinfo=None) >= BATCH_FROM:
        for moment, reason in day_slots(today, ads_norm):
            if reason == "regular":
                candidates.setdefault(moment, reason)
    anchors = first_overwrites(ads_norm)
    pending: list[dict] = []
    for moment, reason in sorted(candidates.items()):
        key = moment.replace(microsecond=0)
        if key in taken or not _slot_still_open(now, key.date(), key, reason):
            continue
        if reason == "regular" and any(abs(key - other) < MIN_GAP for other in taken):
            continue
        if reason != "regular" and key not in anchors and any(abs(key - other) < OVERWRITE_MERGE for other in taken):
            continue
        pending.append({"publish_at": key, "reason": reason})
    return pending


def next_publish(
    now: datetime,
    ads: list,
    occupied: set[datetime] | None = None,
) -> dict | None:
    now = now.astimezone(MSK)
    taken = {item.astimezone(MSK).replace(microsecond=0) for item in (occupied or set())}
    ads_norm = _normalize_ads(ads)
    found: tuple[datetime, str] | None = None
    found_day: date | None = None
    for day in _candidate_days(now):
        for moment, reason in day_slots(day, ads_norm):
            key = moment.replace(microsecond=0)
            if key in taken:
                continue
            if not _slot_still_open(now, day, key, reason):
                continue
            found = (key, reason)
            found_day = day
            break
        if found:
            break
    if not found or found_day is None:
        return None
    publish_at, reason = found
    delta = publish_at - now
    prepare = _should_prepare(now, found_day, publish_at, reason, delta, ads_norm)
    return {
        "publish_at": publish_at,
        "reason": reason,
        "prepare": prepare,
        "seconds_until": int(delta.total_seconds()),
        "in_blackout_now": in_blackout(now, ads_norm),
    }


def delivery_mode(now: datetime, publish_at: datetime, reason: str, ads: list) -> str:
    now = now.astimezone(MSK)
    publish_at = publish_at.astimezone(MSK)
    blocked = in_blackout(now, ads)
    if blocked:
        if publish_at - now > SCHEDULE_BUFFER:
            return "schedule"
        if publish_at > now:
            return "wait_then_send"
        return "abort_blackout"
    if publish_at - now > SCHEDULE_BUFFER:
        return "schedule"
    return "send"
