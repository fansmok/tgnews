from __future__ import annotations

import random
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from newsagent.channel import grid as channel_grid
from newsagent.runtime import parse_iso

MSK = ZoneInfo("Europe/Moscow")
SLOT = timedelta(minutes=30)
AD_HOLD = timedelta(hours=1)
BROADCAST_HOLD = timedelta(minutes=15)
REGULAR_LEAD = timedelta(minutes=45)
OVERWRITE_LEAD = timedelta(minutes=70)
BROADCAST_LEAD = timedelta(minutes=25)
# За сколько до выхода заготавливать пост. Утренний прогон берёт только первый
# обычный пост, даже если до него больше этого запаса. Перебития стартуют,
# когда до начала рекламы осталось столько же.
PREPARE_LEAD = timedelta(minutes=30)
SCHEDULE_BUFFER = timedelta(seconds=20)
LATE_GRACE = timedelta(seconds=180)
# Прошедшая минута перебития не добирается. Раньше окно было 20 минут, и каждый
# вебхук на новой VM слал ещё один пост «сейчас»: в ленте у него время отправки,
# а не минута слота, поэтому следующий прогон снова видел слот пустым.
OVERWRITE_LATE = SCHEDULE_BUFFER
MIN_GAP = timedelta(minutes=45)
OVERWRITE_MERGE = timedelta(minutes=15)
REGULAR_STEP = timedelta(minutes=5)
# Первый пост, число постов и окна дня — shared/channel.json, объект grid.
_GRID = channel_grid()
_opening = _GRID.get("opening") or [10, 0]
_floor = _GRID.get("earliest") or [8, 0]
OPENING_AT = time(int(_opening[0]), int(_opening[1]))
OPENING_FLOOR = time(int(_floor[0]), int(_floor[1]))
DAILY_REGULAR_POSTS = int(_GRID.get("daily_posts") or 4)
_raw_bands = _GRID.get("bands") or [
    [9, 30, 10, 30],
    [13, 30, 14, 30],
    [16, 30, 17, 30],
    [19, 30, 20, 30],
]
POST_BANDS: tuple[tuple[int, int, int, int], ...] = tuple(
    (int(band[0]), int(band[1]), int(band[2]), int(band[3])) for band in _raw_bands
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


def _at(day: date, clock: time) -> datetime:
    return datetime.combine(day, clock, tzinfo=MSK)


def baseline_slots(day: date) -> list[datetime]:
    """Обычный день без рекламы: первый пост в 10:00, остальные три — стабильная минута своего окна."""
    rng = _day_rng(day)
    moments: list[datetime] = [_at(day, OPENING_AT)]
    for band in POST_BANDS[1:]:
        start, end = _band_bounds(day, band)
        span_minutes = max(0, int((end - start).total_seconds() // 60))
        if span_minutes <= 0:
            continue
        offset = (rng.randint(0, span_minutes) // 5) * 5
        moments.append(start + timedelta(minutes=offset))
    return sorted(moments)


def regular_slot_window(day: date, moment: datetime) -> tuple[datetime, datetime] | None:
    moment = moment.astimezone(MSK)
    floor = _at(day, OPENING_FLOOR)
    first_start, first_end = _band_bounds(day, POST_BANDS[0])
    # Реклама сдвинула открытие раньше 9:30 — пост всё ещё утренний и живёт до конца первого окна.
    # Иначе прогон в 8:30 считает 8:15 уже прошедшим и день открывается без новости.
    if floor <= moment < first_start:
        return floor, first_end + LATE_GRACE
    for band in POST_BANDS:
        start, end = _band_bounds(day, band)
        if start <= moment <= end:
            return start, end + LATE_GRACE
    return None


def _occupancy_span(day: date, moment: datetime) -> tuple[datetime, datetime] | None:
    """Какое окно уже занято стоящим постом. Открытие 8:00–10:30 — одно окно, даже если пост уехал раньше 9:30."""
    moment = moment.astimezone(MSK)
    first_start, first_end = _band_bounds(day, POST_BANDS[0])
    if _at(day, OPENING_FLOOR) <= moment <= first_end:
        return _at(day, OPENING_FLOOR), first_end
    window = regular_slot_window(day, moment)
    if not window:
        return None
    start, open_until = window
    return start, open_until - LATE_GRACE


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
    """Первое перебитие — ровно конец паузы.

    Обычная реклама: второе через 30 мин.
    Трансляция («транса»): топ 15 мин, второе перебитие тоже через 15 мин, третье не раньше T+1:30.
    """
    t = ad["time"]
    first = t + ad.get("hold", BROADCAST_HOLD if ad["kind"] == "broadcast" else AD_HOLD)
    if ad["kind"] == "broadcast":
        return [
            (first, "broadcast_overwrite"),
            (first + timedelta(minutes=15), "broadcast_overwrite"),
            (max(t + timedelta(minutes=90), first + timedelta(minutes=60)), "broadcast_overwrite"),
        ]
    return [
        (first, "ad_overwrite"),
        (first + timedelta(minutes=30), "ad_overwrite"),
    ]


def _night_limit(moment: datetime) -> datetime:
    local = moment.astimezone(MSK)
    return datetime.combine(local.date() + timedelta(days=1), BATCH_FROM, tzinfo=MSK)


def _seek_overwrite(start: datetime, ads_norm: list[dict], taken: set[datetime], limit: datetime) -> datetime | None:
    """Минута перебития попала в чужую паузу — ближайшая свободная после неё, шаг 5 минут. Не выбрасывать."""
    probe = start.astimezone(MSK).replace(second=0, microsecond=0)
    if probe.minute % 5:
        probe += timedelta(minutes=5 - (probe.minute % 5))
    while probe < limit:
        if not in_blackout(probe, ads_norm) and all(abs(probe - other) >= OVERWRITE_MERGE for other in taken):
            return probe
        probe += timedelta(minutes=5)
    return None


def _overwrites(ads_norm: list[dict], chosen: list[dict]) -> dict[datetime, str]:
    """Каждая реклама получает все свои перебития. Первое — на конце своей паузы.

    Если минута внутри другой паузы или ближе 15 мин к уже поставленному перебитию, пост
    переезжает на следующую свободную минуту. Он не сливается и не пропадает.
    """
    firsts: dict[datetime, str] = {}
    blocked_firsts: list[tuple[datetime, str]] = []
    extras: list[tuple[datetime, str]] = []
    for ad in chosen:
        for index, (moment, reason) in enumerate(overwrite_slots(ad)):
            key = moment.replace(second=0, microsecond=0)
            if index == 0:
                if in_blackout(key, ads_norm):
                    blocked_firsts.append((key, reason))
                else:
                    firsts.setdefault(key, reason)
            else:
                extras.append((key, reason))
    found = dict(firsts)
    if not chosen:
        return found
    limit = max(_night_limit(ad["time"] + ad.get("hold", AD_HOLD)) for ad in chosen)
    displaced: list[tuple[datetime, str]] = list(blocked_firsts)
    for key, reason in sorted(extras):
        crowded = key in found or any(abs(key - other) < OVERWRITE_MERGE for other in found)
        if in_blackout(key, ads_norm) or crowded:
            displaced.append((key, reason))
            continue
        found[key] = reason
    for key, reason in displaced:
        placed = _seek_overwrite(key, ads_norm, set(found), limit)
        if placed is not None:
            found.setdefault(placed, reason)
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


def _conflicts(moment: datetime, ads_norm: list[dict], others: list[datetime], gap: timedelta) -> bool:
    if in_blackout(moment, ads_norm):
        return True
    if any(timedelta(0) <= ad["time"] - moment < gap for ad in ads_norm):
        return True
    return any(abs(moment - other) < gap for other in others)


def regular_conflict(moment: datetime, ads_norm: list[dict], others: list[datetime]) -> bool:
    """Предпочтительный зазор: не в паузе, не за 45 мин до рекламы и не ближе 45 мин к другому посту.

    Это не повод отменить пост. Если в окне такой минуты нет, пост всё равно ставится — с зазором 15 мин.
    """
    return _conflicts(moment, ads_norm, others, MIN_GAP)


def _hard_conflict(moment: datetime, ads_norm: list[dict], others: list[datetime]) -> bool:
    """Жёсткий запрет: пауза, последние 15 мин перед рекламой, ближе 15 мин к другому посту."""
    return _conflicts(moment, ads_norm, others, OVERWRITE_MERGE)


def _ranked_minutes(candidates: list[datetime], base: datetime, ads_norm: list[dict], others: list[datetime]) -> datetime | None:
    ordered = sorted(
        candidates,
        key=lambda moment: (
            _hard_conflict(moment, ads_norm, others),
            regular_conflict(moment, ads_norm, others),
            abs(moment - base),
            moment < base,
            moment,
        ),
    )
    return next((moment for moment in ordered if not _hard_conflict(moment, ads_norm, others)), None)


def _spare_minute(day: date, base: datetime, ads_norm: list[dict], others: list[datetime]) -> datetime | None:
    """В окне нет минуты — ближайшая свободная с 8:00 до утра следующего дня. Пост не отменяется."""
    floor = _at(day, OPENING_FLOOR)
    limit = datetime.combine(day + timedelta(days=1), BATCH_FROM, tzinfo=MSK)
    steps = int((limit - floor).total_seconds() // REGULAR_STEP.total_seconds())
    return _ranked_minutes([floor + REGULAR_STEP * index for index in range(steps)], base, ads_norm, others)


def _regular_minute(day: date, band: tuple[int, int, int, int], base: datetime, ads_norm: list[dict], others: list[datetime]) -> datetime | None:
    """Минута окна. Если реклама заняла всё окно — ближайшая свободная минута дня, пост остаётся в сетке."""
    start, end = _band_bounds(day, band)
    steps = int((end - start).total_seconds() // REGULAR_STEP.total_seconds())
    inside = _ranked_minutes([start + REGULAR_STEP * index for index in range(steps + 1)], base, ads_norm, others)
    if inside is not None and start <= inside <= end:
        return inside
    return _spare_minute(day, base, ads_norm, others)


def _opening_regular(day: date, ads_norm: list[dict], others: list[datetime]) -> datetime | None:
    """Первый пост дня — обычная новость в 10:00.

    Реклама после неё может стоять в любой час. Если реклама в любой момент накрывает
    10:00, стоит ближе 45 минут или ставит дневное перебитие раньше новости, пост шагает
    раньше по 5 минут, не раньше 8:00, и остаётся первым в дне.
    """
    anchor = _at(day, OPENING_AT)
    floor = _at(day, OPENING_FLOOR)
    daytime = []
    for moment in others:
        local = moment.astimezone(MSK)
        if local.date() == day and (local.hour, local.minute) >= (OPENING_FLOOR.hour, OPENING_FLOOR.minute):
            daytime.append(local.replace(second=0, microsecond=0))
    moment = anchor
    while moment >= floor:
        leads = all(moment < block for block in daytime)
        if leads and not regular_conflict(moment, ads_norm, others):
            return moment
        moment -= REGULAR_STEP
    return None


def day_slots(day: date, ads: list) -> list[tuple[datetime, str]]:
    """Перебития рекламы этого дня + обычные окна.

    Первый пост — обычная новость в 10:00. Реклама дальше может быть в любой час;
    если она иначе открыла бы день, новость сдвигается раньше (до 8:00). Четыре обычных
    поста ставятся всегда: нет минуты в окне — берётся ближайшая свободная, пост не отменяется.
    Перебития к этим четырём не относятся и не занимают их место.
    """
    norm_ads = _normalize_ads(ads)
    ads_today = [ad for ad in norm_ads if ad["time"].date() == day]
    overwrites = _overwrites(norm_ads, ads_today)
    planned: list[tuple[datetime, str]] = sorted(overwrites.items())
    opening = _opening_regular(day, norm_ads, list(overwrites))
    bands = POST_BANDS[1:] if opening is not None else POST_BANDS
    bases = baseline_slots(day)[1:] if opening is not None else baseline_slots(day)
    others = list(overwrites)
    if opening is not None:
        planned.append((opening, "regular"))
        others.append(opening)
    for band, base in zip(bands, bases):
        moment = _regular_minute(day, band, base, norm_ads, others)
        if moment is None:
            continue
        planned.append((moment, "regular"))
        others.append(moment)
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

    Перебитие занято только своей точной минутой. Обычное окно занято, только если в нём уже стоит
    свой пост (не чужое перебитие). Пост в 40 минутах не отменяет окно. Ближе 15 минут второй пост не ставится.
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
    reserved = set(overwrite_minutes(ads_norm))
    pending: list[dict] = []
    for moment, reason in sorted(candidates.items()):
        key = moment.replace(microsecond=0)
        if key in taken or not _slot_still_open(now, key.date(), key, reason):
            continue
        if reason == "regular":
            span = _occupancy_span(key.date(), key)
            if span and any(span[0] <= other <= span[1] and other not in reserved for other in taken):
                continue
            if any(abs(key - other) < OVERWRITE_MERGE for other in taken):
                continue
        elif key not in anchors and any(abs(key - other) < OVERWRITE_MERGE for other in taken):
            continue
        pending.append({"publish_at": key, "reason": reason})
    return pending


def _opener_moment(now: datetime, ads: list) -> datetime | None:
    """Первый обычный пост сегодня. До 8:00 его ещё не заготавливают."""
    now = now.astimezone(MSK)
    if now.timetz().replace(tzinfo=None) < BATCH_FROM:
        return None
    for moment, reason in day_slots(now.date(), ads):
        if reason == "regular":
            return moment.astimezone(MSK).replace(microsecond=0)
    return None


def _owning_ad(moment: datetime, ads_norm: list[dict]) -> dict | None:
    """Реклама, чьё перебитие ближе всего к этой минуте."""
    moment = moment.astimezone(MSK).replace(second=0, microsecond=0)
    best: dict | None = None
    best_delta: timedelta | None = None
    for ad in ads_norm:
        for slot, _reason in overwrite_slots(ad):
            delta = abs(slot.replace(second=0, microsecond=0) - moment)
            if best_delta is None or delta < best_delta:
                best = ad
                best_delta = delta
    if best is None or best_delta is None or best_delta > timedelta(minutes=90):
        return None
    return best


def slots_due(now: datetime, pending: list[dict], ads: list) -> list[dict]:
    """Какие слоты из уже составленного расписания готовить в этом прогоне.

    Утро (с 8:00) берёт только первый обычный пост. Следующие обычные — когда до
    выхода осталось не больше PREPARE_LEAD. Перебития — когда до рекламы осталось
    не больше PREPARE_LEAD, либо когда до самой минуты перебития уже столько же.
    """
    now = now.astimezone(MSK)
    ads_norm = _normalize_ads(ads)
    opener = _opener_moment(now, ads)
    due: list[dict] = []
    seen: set[datetime] = set()
    for item in pending:
        moment = item["publish_at"].astimezone(MSK).replace(microsecond=0)
        if moment in seen:
            continue
        reason = item["reason"]
        take = moment - now <= PREPARE_LEAD
        if not take and reason == "regular" and opener is not None and moment == opener:
            take = True
        if not take and reason != "regular":
            owner = _owning_ad(moment, ads_norm)
            if owner is not None and now >= owner["time"] - PREPARE_LEAD:
                take = True
        if take:
            seen.add(moment)
            due.append(item)
    return due


def _wake_for(item: dict, ads_norm: list[dict], opener: datetime | None) -> datetime:
    moment = item["publish_at"].astimezone(MSK).replace(microsecond=0)
    options = [moment - PREPARE_LEAD]
    if item["reason"] == "regular" and opener is not None and moment == opener:
        options.append(datetime.combine(moment.date(), BATCH_FROM, tzinfo=MSK))
    elif item["reason"] != "regular":
        owner = _owning_ad(moment, ads_norm)
        if owner is not None:
            options.append(owner["time"].astimezone(MSK) - PREPARE_LEAD)
    return min(options)


def prepare_wakes(now: datetime, pending: list[dict], ads: list) -> list[datetime]:
    """Все будущие минуты, когда агент должен проснуться и заготовить пост.

    Утро (8:00) сюда не входит, если оно уже прошло: его будит один дневной cron.
    Два перебития одной рекламы делят одну минуту пробуждения.
    """
    now = now.astimezone(MSK)
    ads_norm = _normalize_ads(ads)
    opener = _opener_moment(now, ads)
    found: set[datetime] = set()
    for item in pending:
        wake = _wake_for(item, ads_norm, opener).astimezone(MSK).replace(microsecond=0)
        if wake > now:
            found.add(wake)
    return sorted(found)


def next_prepare_at(now: datetime, pending: list[dict], ads: list) -> datetime | None:
    """Когда в следующий раз пора заготавливать ещё не взятый слот."""
    now = now.astimezone(MSK)
    wakes = prepare_wakes(now, pending, ads)
    if wakes:
        return wakes[0]
    if now.timetz().replace(tzinfo=None) < BATCH_FROM:
        return datetime.combine(now.date(), BATCH_FROM, tzinfo=MSK)
    return None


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


def immediate_send_block(now: datetime, publish_at: datetime, sent: list[datetime] | None = None) -> str:
    """Живая отправка вместо отложки. Пустая строка — можно слать прямо сейчас.

    Минута слота уже прошла — не шлём: пост вышел бы в случайное время вебхука.
    Пост в ленте за последние 15 минут тоже закрывает отправку, даже если его
    дата не совпала с минутой слота.
    """
    now = now.astimezone(MSK)
    publish_at = publish_at.astimezone(MSK)
    if now - publish_at > SCHEDULE_BUFFER:
        return "abort_too_late"
    for moment in sent or []:
        moment = moment.astimezone(MSK)
        if timedelta(0) <= now - moment < OVERWRITE_MERGE:
            return "abort_too_close"
    return ""
