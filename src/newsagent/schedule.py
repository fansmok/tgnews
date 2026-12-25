from __future__ import annotations

import random
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from newsagent.channel import grid as channel_grid
from newsagent.runtime import parse_iso

MSK = ZoneInfo("Europe/Moscow")
SLOT = timedelta(minutes=30)
AD_HOLD = timedelta(hours=1)
BROADCAST_HOLD = timedelta(minutes=15)
REGULAR_LEAD = timedelta(minutes=45)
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
CONFLICT_BEFORE_AD = timedelta(minutes=30)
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
AUTO_END = time.fromisoformat(_GRID["end"]) if "end" in _GRID else None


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
    """Без рекламы первый пост выходит в точное время, остальные в стабильную минуту своего окна."""
    rng = _day_rng(day)
    moments: list[datetime] = [_at(day, OPENING_AT)]
    for band in POST_BANDS[1:]:
        start, end = _band_bounds(day, band)
        span_minutes = max(0, int((end - start).total_seconds() // 60))
        if span_minutes == 0:
            moments.append(start)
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


@dataclass(frozen=True)
class _Overwrite:
    start: datetime
    target: datetime
    reason: str
    index: int


def _overwrite_plan(ads_norm: list[dict]) -> dict[datetime, _Overwrite]:
    """Общий план по обе стороны полуночи. При переносе сохраняем владельца и время подготовки."""
    if not ads_norm:
        return {}
    intervals = [(ad["time"], ad["time"] + ad["hold"]) for ad in ads_norm]
    found: dict[datetime, _Overwrite] = {}
    displaced: list[_Overwrite] = []

    def free(moment: datetime) -> bool:
        return not any(start <= moment < end for start, end in intervals) and all(
            abs(moment - other) >= OVERWRITE_MERGE for other in found
        )

    requests = [
        _Overwrite(ad["time"], moment.replace(second=0, microsecond=0), reason, index)
        for ad in ads_norm
        for index, (moment, reason) in enumerate(overwrite_slots(ad))
    ]
    # Сначала сохраняем точные концы пауз, затем остальные свободные минуты.
    # При общем конце пауз второе перебитие тоже нужно поставить.
    for request in sorted(requests, key=lambda item: (item.index != 0, item.target, item.start)):
        if free(request.target):
            found[request.target] = request
        else:
            displaced.append(request)
    for request in displaced:
        probe = request.target + timedelta(minutes=(-request.target.minute) % 5)
        limit = _night_limit(request.target)
        while probe < limit:
            if free(probe):
                found[probe] = request
                break
            probe += REGULAR_STEP
    return found


def first_overwrites(ads: list) -> set[datetime]:
    """Точные концы пауз, на которые удалось поставить первое перебитие."""
    return {at for at, slot in _overwrite_plan(_normalize_ads(ads)).items() if not slot.index and at == slot.target}


def overwrite_minutes(ads: list) -> dict[datetime, str]:
    return {at: slot.reason for at, slot in _overwrite_plan(_normalize_ads(ads)).items()}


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
    """Жёсткий запрет: пауза, последние 30 мин перед рекламой, ближе 15 мин к другому посту."""
    return _conflicts(moment, ads_norm, others, OVERWRITE_MERGE) or any(
        timedelta(0) <= ad["time"] - moment < CONFLICT_BEFORE_AD for ad in ads_norm
    )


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
    fallback = None
    moment = anchor
    while moment >= floor:
        leads = all(moment < block for block in daytime)
        if leads and not regular_conflict(moment, ads_norm, others):
            return moment
        if leads and fallback is None and not _hard_conflict(moment, ads_norm, others):
            fallback = moment
        moment -= REGULAR_STEP
    return fallback


def _fit_regulars(day: date, targets: list[datetime], ads: list[dict], busy: list[datetime],
                  earliest: datetime) -> list[datetime]:
    """Сначала ищем место для всех с шагом 45 минут. Уменьшаем интервал лишь при нехватке места."""
    if not targets:
        return []
    start = _at(day, OPENING_AT)
    end = _at(day, AUTO_END)
    free = []
    probe = start
    while probe <= end:
        if probe >= earliest and not _hard_conflict(probe, ads, busy):
            free.append(probe)
        probe += REGULAR_STEP
    for minutes in range(45, 14, -5):
        gap = timedelta(minutes=minutes)
        allowed = [t for t in free if not _conflicts(t, ads, busy, gap)]
        # Проход справа оставляет место для каждого следующего поста.
        latest = []
        for t in reversed(allowed):
            if not latest or latest[-1] - t >= gap:
                latest.append(t)
                if len(latest) == len(targets):
                    break
        if len(latest) == len(targets):
            break
    result = []
    for base, limit in zip(targets, reversed(latest)):
        options = (t for t in allowed if t <= limit and (not result or t - result[-1] >= gap))
        result.append(min(options, key=lambda t: abs(t - base)))
    return result


def regular_occupancy(day: date, ads: list, occupied: set[datetime]) -> set[datetime]:
    """Существующие посты дня, кроме минут рекламы и её перебитий."""
    reserved = set(overwrite_minutes(ads)) | {ad["time"] for ad in _normalize_ads(ads)}
    return {t for t in occupied if _at(day, BATCH_FROM) <= t < midnight(day + timedelta(days=1))
            and t not in reserved}


def _remaining_regulars(now: datetime, ads: list[dict], plan: dict[datetime, _Overwrite],
                        taken: set[datetime], targets: list[datetime]) -> list[datetime]:
    today = now.date()
    existing = regular_occupancy(today, ads, taken)
    # Даже перенесённый вручную пост расходует ровно одно место в дневной норме.
    for t in sorted(existing, key=lambda t: (t not in targets, t)):
        if targets:
            targets.remove(min(targets, key=lambda base: abs(t - base)))
    busy = list(plan) + [t for t in taken if abs(t - now) < timedelta(days=1)]
    if all(t >= now - SCHEDULE_BUFFER and not _hard_conflict(t, ads, busy) for t in targets):
        return targets
    # При смене нормы днём добираем пропущенные места только в оставшееся время.
    first = now + timedelta(minutes=15)
    if targets and targets[0] < first:
        span = max(timedelta(), _at(today, AUTO_END) - first)
        targets = [first + i * span / max(1, len(targets) - 1) for i in range(len(targets))]
    return _fit_regulars(today, targets, ads, busy, first)


def day_slots(day: date, ads: list) -> list[tuple[datetime, str]]:
    """Обычные новости по сетке плюс отдельные перебития рекламы."""
    norm_ads = _normalize_ads(ads)
    return _day_slots(day, norm_ads, _overwrite_plan(norm_ads))


def _day_slots(day: date, norm_ads: list[dict], plan: dict[datetime, _Overwrite]) -> list[tuple[datetime, str]]:
    planned = [(at, slot.reason) for at, slot in plan.items() if slot.start.date() == day]
    others = list(plan)
    opening = _opening_regular(day, norm_ads, others)
    bands = POST_BANDS[1:] if opening is not None else POST_BANDS
    bases = baseline_slots(day)[1:] if opening is not None else baseline_slots(day)
    if opening is not None:
        planned.append((opening, "regular"))
        others.append(opening)
    if AUTO_END is not None:
        regulars = _fit_regulars(day, bases, norm_ads, others, _at(day, OPENING_AT))
        return sorted(planned + [(t, "regular") for t in regulars])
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
    return sorted(
        (at, slot.reason) for at, slot in _overwrite_plan(norm_ads).items()
        if slot.start.date() == night_end.date() and slot.start < night_end
    )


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
    if reason != "regular":
        return bool(slots_due(now, [{"publish_at": publish_at, "reason": reason}], ads))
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
    taken = {item.astimezone(MSK).replace(second=0, microsecond=0) for item in (occupied or set())}
    ads_norm = _normalize_ads(ads)
    today = now.date()
    # Перебития нужны в любое время суток: реклама вчера в 23:00 или пост рекламы после полуночи.
    plan = _overwrite_plan(ads_norm)
    night_end = _night_limit(now)
    candidates = {at: slot.reason for at, slot in plan.items() if slot.start < night_end}
    if now.timetz().replace(tzinfo=None) >= BATCH_FROM:
        targets = [t for t, reason in _day_slots(today, ads_norm, plan) if reason == "regular"]
        if AUTO_END is not None:
            targets = _remaining_regulars(now, ads_norm, plan, taken, targets)
        for moment in targets:
            candidates.setdefault(moment, "regular")
    reserved = set(plan)
    pending: list[dict] = []
    for moment, reason in sorted(candidates.items()):
        key = moment.replace(microsecond=0)
        if key in taken or not _slot_still_open(now, key.date(), key, reason):
            continue
        if reason == "regular" and AUTO_END is None:
            span = _occupancy_span(key.date(), key)
            if span and any(span[0] <= other <= span[1] and other not in reserved for other in taken):
                continue
        if any(abs(key - other) < OVERWRITE_MERGE for other in taken):
            continue
        pending.append({"publish_at": key, "reason": reason})
    return pending


def recover_late_regulars(now: datetime, pending: list[dict], ads: list, occupied: set[datetime]) -> tuple[list[dict], list[datetime]]:
    """При запоздалом запуске открываем свежий слот лишь внутри ещё свободного обычного окна.

    До выбора сюжета оставляем хотя бы один шаг на подготовку. Перебития не догоняем.
    """
    now = now.astimezone(MSK)
    result = []
    missed = []
    if not any(item["reason"] == "regular" and item["publish_at"] < now - SCHEDULE_BUFFER for item in pending):
        return pending, []
    norm = _normalize_ads(ads)
    others = [*occupied, *overwrite_minutes(ads), *(item["publish_at"] for item in pending)]
    for item in pending:
        target = item["publish_at"]
        if item["reason"] != "regular" or target >= now - SCHEDULE_BUFFER:
            result.append(item)
            continue
        span = _occupancy_span(target.date(), target)
        if span and now - target <= SLOT:
            probe = target + REGULAR_STEP
            neighbours = [t for t in others if t != target]
            while probe <= min(span[1], target + SLOT):
                if probe >= now + REGULAR_STEP and not _hard_conflict(probe, norm, neighbours):
                    result.append({**item, "publish_at": probe})
                    others.append(probe)
                    break
                probe += REGULAR_STEP
            else:
                missed.append(target)
        else:
            missed.append(target)
    return sorted(result, key=lambda item: item["publish_at"]), missed


def _opener_moment(now: datetime, ads: list) -> datetime | None:
    """Первый обычный пост сегодня. До 8:00 его ещё не заготавливают."""
    now = now.astimezone(MSK)
    if now.timetz().replace(tzinfo=None) < BATCH_FROM:
        return None
    for moment, reason in day_slots(now.date(), ads):
        if reason == "regular":
            return moment.astimezone(MSK).replace(microsecond=0)
    return None


def slots_due(now: datetime, pending: list[dict], ads: list) -> list[dict]:
    """Какие слоты из уже составленного расписания готовить в этом прогоне.

    Утро (с 8:00) берёт только первый обычный пост. Следующие обычные — когда до
    выхода осталось не больше PREPARE_LEAD. Перебития — когда до рекламы осталось
    не больше PREPARE_LEAD, либо когда до самой минуты перебития уже столько же.
    """
    now = now.astimezone(MSK)
    plan = _overwrite_plan(_normalize_ads(ads))
    opener = _opener_moment(now, ads)
    due: list[dict] = []
    seen: set[datetime] = set()
    for item in pending:
        moment = item["publish_at"].astimezone(MSK).replace(microsecond=0)
        if moment not in seen and _wake_for(item, plan, opener) <= now:
            seen.add(moment)
            due.append(item)
    return due


def _wake_for(item: dict, plan: dict[datetime, _Overwrite], opener: datetime | None) -> datetime:
    moment = item["publish_at"].astimezone(MSK).replace(microsecond=0)
    if item["reason"] == "regular" and moment == opener:
        return datetime.combine(moment.date(), BATCH_FROM, tzinfo=MSK)
    if item["reason"] != "regular" and moment in plan:
        return plan[moment].start - PREPARE_LEAD
    return moment - PREPARE_LEAD


def prepare_wakes(now: datetime, pending: list[dict], ads: list) -> list[datetime]:
    """Все будущие минуты, когда агент должен проснуться и заготовить пост.

    Утро (8:00) сюда не входит, если оно уже прошло: его будит один дневной cron.
    Два перебития одной рекламы делят одну минуту пробуждения.
    """
    now = now.astimezone(MSK)
    plan = _overwrite_plan(_normalize_ads(ads))
    opener = _opener_moment(now, ads)
    found: set[datetime] = set()
    for item in pending:
        wake = _wake_for(item, plan, opener).astimezone(MSK).replace(microsecond=0)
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
    taken = occupied or set()
    ads_norm = _normalize_ads(ads)
    # Тот же план, что и у day, включая незакрытые перебития вчерашней рекламы.
    pending = batch_slots(now, ads_norm, taken)
    if now.time() < BATCH_FROM:
        pending += [item for item in batch_slots(_at(now.date(), BATCH_FROM), ads_norm, taken) if item["reason"] == "regular"]
    if not pending:
        tomorrow = now.date() + timedelta(days=1)
        pending = batch_slots(_at(tomorrow, BATCH_FROM), ads_norm, taken)
    if not pending:
        return None
    first = min(pending, key=lambda item: item["publish_at"])
    publish_at, reason = first["publish_at"], first["reason"]
    found_day = publish_at.date()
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
